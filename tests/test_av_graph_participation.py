"""音视频/图片内容参与知识图谱构建的验证测试。

结论背景（2026-09-23 审计）：
- 图片：OCR 文本即 ParseResult.markdown，原本就走微观图谱抽取 ✅；
- 音视频：ASR 转写文本（深度模式含画面描述）同样是 ParseResult.markdown，
  但此前被 _build_knowledge_graph 显式排除 ❌ —— 本轮修复；
- 全局引擎（global_graph）：显式语料构建，无任何模态过滤 ✅ 无需改动。

本文件锁定：音视频任务不再被短路，转写文本进入图谱抽取流水线；
enable_kg 能力清单覆盖四种文件模态；无关行为不受影响。

补充（2026-10-08）：后端修好之后功能**端到端仍然不通** —— 前端向导的
`buildImportConfig` 把 enable_kg / enable_overview 写在了 `hasTextContent`
（= 文档或图片）分支里，只传音视频时这几个键根本不进 payload，后端
`_kg_requested()` 读到空值照样不建图。前端已改为按「有文件」门控，
对应回归测试见 `components/knowledge/add-data-wizard/__tests__/build-import-config.kg.test.ts`。
本文件另加 `TestTranscriptEntityNameHygiene`，锁定转写正文里的时间戳不会被
当成实体名的一部分。
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.services import import_capabilities, import_task_service


def _task(filename: str, *, markdown: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        task_id="t-av-1", kb_id=1, filename=filename, markdown=markdown,
        tenant_id=1, owner_id=1, config='{"enable_kg": true}',
    )


def _result(markdown: str) -> SimpleNamespace:
    return SimpleNamespace(markdown=markdown)


class TestAudioVideoParticipateInGraph:
    def test_audio_task_not_short_circuited(self):
        """音频任务：转写文本非空时必须进入图谱构建（不再 return None）。"""
        with patch.object(
            import_task_service, "update_progress", lambda *a, **kw: None
        ), patch(
            "app.services.knowledge_graph.ingestion.build_for_task",
            return_value={"status": "built", "node_count": 3, "edge_count": 4},
        ) as mocked:
            payload = import_task_service._build_knowledge_graph(
                None, _task("课堂录音.mp3", markdown="本讲介绍 Spring Boot 的"
                            "自动装配原理与 RESTful 接口设计，并配套电商后端实训。"),
                _result("本讲介绍 Spring Boot 的自动装配原理与"
                        "RESTful 接口设计，并配套电商后端实训。"))
        assert mocked.called, "音视频任务应调用图谱构建"
        assert payload["status"] == "built"

    def test_video_task_not_short_circuited(self):
        with patch.object(
            import_task_service, "update_progress", lambda *a, **kw: None
        ), patch(
            "app.services.knowledge_graph.ingestion.build_for_task",
            return_value={"status": "built"},
        ) as mocked:
            import_task_service._build_knowledge_graph(
                None, _task("实训演示.mp4", markdown="画面：PLC 梯形图调试过程…"),
                _result("画面：PLC 梯形图调试过程…"))
        assert mocked.called

    def test_empty_transcript_still_skips(self):
        """转写为空（如静音音频）仍然跳过——空文本没有抽取意义。"""
        with patch(
            "app.services.knowledge_graph.ingestion.build_for_task"
        ) as mocked:
            payload = import_task_service._build_knowledge_graph(
                None, _task("静音.wav", markdown="   "), _result("   "))
        assert payload is None and not mocked.called

    def test_capability_covers_all_file_modalities(self):
        """能力清单：enable_kg 适用于 document/image/audio/video 四种模态。"""
        item = next(x for x in import_capabilities.IMPORT_CAPABILITIES
                    if x["key"] == "enable_kg")
        assert set(item["applies_to"]) >= {"document", "image", "audio", "video"}
        # 契约：四种模态的 payload 均通过后端校验
        for modality in ("document", "image", "audio", "video"):
            import_capabilities.reject_unconsumed_keys(
                {"enable_kg": True}, has_url=False, has_files=True)
            picked = import_capabilities.split_config(
                {"enable_kg": True}, modality="file")
            assert picked == {"enable_kg": True}


class TestGlobalEngineHasNoModalityFilter:
    def test_no_media_type_filter_in_global_engine(self):
        """全局引擎源码不含任何模态过滤（显式语料天然覆盖转写/OCR 文本）。"""
        import inspect

        from app.services.global_graph import pipeline, summarizer

        for module in (pipeline, summarizer):
            source = inspect.getsource(module)
            for token in ("is_audio", "is_video", "is_image", "media_type"):
                assert token not in source, (
                    f"{module.__name__} 出现模态过滤 {token}——全局引擎不应有")


class TestTranscriptEntityNameHygiene:
    """转写文稿的正文形如 `[00:01:23] 说话人：正文`，实体名不能把来源标记带进去。

    提示词里已要求模型忽略时间戳与说话人标签，但那只是「要求」；这里是入库前的
    确定性兜底——实体名不可能以时间戳开头，剥掉永远不会误伤正常名字。
    """

    def test_strips_leading_timestamp(self):
        from app.services.knowledge_graph.ingestion import _norm_name

        assert _norm_name("[00:01:23] 反向传播算法") == "反向传播算法"
        assert _norm_name("00:01:23 反向传播算法") == "反向传播算法"
        assert _norm_name("[1:02:03] 数据结构") == "数据结构"

    def test_keeps_normal_names_intact(self):
        from app.services.knowledge_graph.ingestion import _norm_name

        # 正常文档里的名字不受影响（回归保护）
        assert _norm_name("《数据结构》") == "数据结构"
        assert _norm_name("  MySQL 8.0 ") == "MySQL8.0"
        # 名字中间出现冒号数字不算时间戳前缀，不应被误剥
        assert _norm_name("第3章:2 线性表") == "第3章:2线性表"

    def test_extraction_pipeline_cleans_transcript_names(self):
        """端到端：模型若把时间戳带进实体名，清洗阶段要能剥掉。"""
        from app.services.knowledge_graph.ingestion import _clean_extraction

        out = _clean_extraction({
            "courses": [{"name": "[00:00:05] 机器学习"}],
            "knowledge_points": [
                {"course": "[00:00:05] 机器学习", "name": "[00:12:40] 梯度下降"},
            ],
            "practicums": [], "tools": [], "prerequisites": [],
        })
        assert out.courses == [
            {"name": "机器学习", "course_code": "", "credit": None}]
        # 关系端点跟着一起被清洗，所以能正确落在实体清单内
        assert out.knowledge_points == [
            {"course": "机器学习", "name": "梯度下降"}]

