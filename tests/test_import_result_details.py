"""任务结果详情（分块/向量数量、模型、配图 OCR 抽取）的测试。"""
import json
from types import SimpleNamespace

from app.core.config import settings
from app.models.import_task import KnowledgeImportTask
from app.services import import_task_service


def test_extract_picture_texts_associates_with_image_link():
    markdown = (
        "正文一段\n\n"
        "![picture_1](picture_1.png)\n\n"
        "> **图中文字**：第一张图的文字\n>\n> **视觉语义描述**：一张趋势图\n\n"
        "![picture_2](picture_2.png)\n\n"
        "> **图中文字**：第二张图\n"
    )
    items = import_task_service.extract_picture_texts(markdown)
    assert items == [
        {"image": "picture_1.png", "label": "图中文字", "text": "第一张图的文字"},
        {"image": "picture_1.png", "label": "视觉语义描述", "text": "一张趋势图"},
        {"image": "picture_2.png", "label": "图中文字", "text": "第二张图"},
    ]


def test_extract_picture_texts_uses_picture_marker():
    # 表格内图片的配图文字被移到表后，靠引用定义建立归属（渲染时不可见）
    markdown = (
        "| 姓名 | 签名 |\n"
        "| --- | --- |\n"
        "| 张三 | ![picture_4](picture_4.png) |\n\n"
        "[//]: # (picture: picture_4.png)\n"
        "> **图中文字**：张 三\n\n"
        "[//]: # (picture: picture_5.png)\n"
        "> **图中文字**：李 四\n"
    )
    items = import_task_service.extract_picture_texts(markdown)
    assert items == [
        {"image": "picture_4.png", "label": "图中文字", "text": "张 三"},
        {"image": "picture_5.png", "label": "图中文字", "text": "李 四"},
    ]


def test_extract_picture_texts_ignores_plain_quotes_and_empty():
    # 原文自带的普通引用块（没有「**标签**：」形态）不会被当成配图文字
    assert import_task_service.extract_picture_texts("> 普通引用\n\n正文") == []
    assert import_task_service.extract_picture_texts("") == []


def test_task_result_property_parses_json():
    assert KnowledgeImportTask(result_json='{"chunk_count": 3}').result == {
        "chunk_count": 3
    }
    assert KnowledgeImportTask(result_json=None).result is None
    assert KnowledgeImportTask(result_json="not json").result is None
    assert KnowledgeImportTask(result_json='"str"').result is None


def test_task_source_file_resolves_across_roots(monkeypatch, tmp_path):
    """上传件在 UPLOAD_DIR、URL 页面/附件在 PARSED_DIR，两处都要找得到；越界不返回。"""
    upload_root = tmp_path / "uploads"
    parsed_root = tmp_path / "parsed"
    upload_file = upload_root / "kb_1" / "a.pdf"
    upload_file.parent.mkdir(parents=True)
    upload_file.write_bytes(b"x")
    page_file = parsed_root / "url_1" / "t1" / "page.txt"
    page_file.parent.mkdir(parents=True)
    page_file.write_text("hi", encoding="utf-8")
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_root))
    monkeypatch.setattr(settings, "PARSED_DIR", str(parsed_root))

    upload_task = KnowledgeImportTask(source_path=str(upload_file))
    assert import_task_service.task_source_file(upload_task) == upload_file

    page_task = KnowledgeImportTask(source_path=str(page_file))
    assert import_task_service.task_source_file(page_task) == page_file

    outside = tmp_path / "evil.txt"
    outside.write_text("x", encoding="utf-8")
    outside_task = KnowledgeImportTask(source_path=str(outside))
    assert import_task_service.task_source_file(outside_task) is None

    missing_task = KnowledgeImportTask(source_path=str(upload_root / "kb_1" / "gone.pdf"))
    assert import_task_service.task_source_file(missing_task) is None


def test_build_result_json_with_document_outcome():
    parse_result = SimpleNamespace(models_used=[{"purpose": "版面解析", "model": "docling"}])
    doc = SimpleNamespace(chunk_count=7)
    payload = json.loads(
        import_task_service._build_result_json(
            parse_result,
            doc_outcome=doc,
            audio_outcome=None,
            video_outcome=None,
            embedding_model_name="bge-m3",
        )
    )
    assert payload["chunk_count"] == 7
    assert payload["vector_count"] == 7
    assert payload["models"] == [
        {"purpose": "版面解析", "model": "docling"},
        {"purpose": "文本向量化", "model": "bge-m3"},
    ]


def test_build_result_json_includes_chunk_quality():
    parse_result = SimpleNamespace(models_used=[])
    doc_outcome = SimpleNamespace(
        chunk_count=5,
        quality={"resolved_strategy": "structure", "table_chunks": 2},
    )
    payload = json.loads(
        import_task_service._build_result_json(
            parse_result,
            doc_outcome=doc_outcome,
            audio_outcome=None,
            video_outcome=None,
            embedding_model_name="bge-m3",
        )
    )
    assert payload["chunk_quality"]["resolved_strategy"] == "structure"
    assert payload["chunk_quality"]["table_chunks"] == 2


def test_build_result_json_with_video_outcome():
    from app.services.video_indexer import VideoIndexResult

    parse_result = SimpleNamespace(models_used=[])
    video = VideoIndexResult(transcript_chunks=5, visual_chunks=2, collection="c")
    payload = json.loads(
        import_task_service._build_result_json(
            parse_result,
            doc_outcome=None,
            audio_outcome=None,
            video_outcome=video,
            embedding_model_name="bge-m3",
        )
    )
    # 分块数只算转写文案块，向量数包含画面描述
    assert payload["chunk_count"] == 5
    assert payload["vector_count"] == 7


def test_build_result_json_without_indexing():
    parse_result = SimpleNamespace(models_used=[{"purpose": "语音转写", "model": "paraformer-zh"}])
    payload = json.loads(
        import_task_service._build_result_json(
            parse_result,
            doc_outcome=None,
            audio_outcome=None,
            video_outcome=None,
            embedding_model_name="bge-m3",
        )
    )
    # 未启用向量化：数量留空，也不追加向量化模型
    assert payload["chunk_count"] is None
    assert payload["vector_count"] is None
    assert payload["models"] == [{"purpose": "语音转写", "model": "paraformer-zh"}]
