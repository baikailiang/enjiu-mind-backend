"""
文档 / 图片向量化：把解析出来的 Markdown 正文切块，用 bge-m3 转成向量写进 Milvus。

在 worker 里由 `import_task_service` 在解析成功之后调用，链路是：

    document_parser（docling 解析 / OCR / 纯文本直读）-> Markdown 正文
      -> text_chunker 按向导的切分策略分块（语义 / 固定长度 / 问答对）
      -> embedding_client 调 bge-m3 换向量
      -> milvus_client 写入

与音视频写同一个集合，靠 media_type 区分：
- `document`：PDF / Word / PPT / Excel / HTML / Markdown / CSV / 纯文本，
  正文是文档里本来就有的文字，content_kind 记 `text`；
- `image`：整个文件就是一张图，正文全部来自 OCR，content_kind 记 `ocr`。

文档没有播放时间点，start_ms / end_ms 一律为 0；命中后靠 `section`
（标题路径）和 `chunk_index` 定位在文档的哪一节。检索本身不在本次范围内。
"""
import logging
from dataclasses import dataclass
from typing import Callable, Optional

from app.core.config import settings
from app.services import embedding_client, milvus_client, text_chunker
from app.services.embedding_client import EmbeddingConfig

log = logging.getLogger(__name__)


@dataclass
class DocumentIndexResult:
    """一次文档向量化入库的结果，只用于日志与上层回写。"""

    chunk_count: int
    collection: str
    strategy: str


def is_configured(embedding_config: Optional[EmbeddingConfig] = None) -> bool:
    """三样都齐了才做向量化：总开关、向量化服务、向量库。

    embedding_config 是知识库（或模型中心默认）解析出的模型配置——有它就不
    要求 settings 里的 EMBEDDING_API_BASE。任缺一样就跳过（记一条日志），
    不让「还没搭好向量服务」的环境导入不了文档。
    """
    return (
        settings.DOCUMENT_INDEX_ENABLED
        and embedding_client.is_configured(embedding_config)
        and milvus_client.is_configured()
    )


def resolve_media_type(filename: str) -> str:
    """按文件名判断这份资料写进库里算 document 还是 image。"""
    from app.services.document_formats import is_image

    return (
        milvus_client.MEDIA_TYPE_IMAGE
        if is_image(filename)
        else milvus_client.MEDIA_TYPE_DOCUMENT
    )


def _content_kind(media_type: str) -> str:
    """图片的正文全是 OCR 认出来的，文档的正文本来就在文件里。"""
    return (
        milvus_client.CONTENT_KIND_OCR
        if media_type == milvus_client.MEDIA_TYPE_IMAGE
        else milvus_client.CONTENT_KIND_TEXT
    )


def index_markdown(
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    markdown: str,
    config: dict,
    progress: Optional[Callable[[str, int, str], None]] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
) -> DocumentIndexResult:
    """把一份文档（或图片 OCR 结果）的正文向量化入库，返回写入的块数。

    任何一步失败都抛 RuntimeError：上层会把它落到任务的失败原因里，
    毕竟「解析成功但没进向量库」的任务看起来是成功的，最容易埋坑。
    """
    options = text_chunker.options_from_config(config)
    chunks = text_chunker.chunk_markdown(markdown, options)
    if progress:
        progress("chunking", 50, "内容切分完成")
    if not chunks:
        log.info("文档没有可向量化的正文，跳过：task_id=%s", task_id)
        return DocumentIndexResult(0, settings.MILVUS_COLLECTION, options.strategy)

    media_type = resolve_media_type(filename)
    content_kind = _content_kind(media_type)
    rows = [
        milvus_client.build_row(
            kb_id=kb_id,
            task_id=task_id,
            filename=filename,
            media_type=media_type,
            content_kind=content_kind,
            chunk_index=chunk.index,
            # 文档没有播放定位这回事，时间字段留 0
            start_ms=0,
            end_ms=0,
            text=chunk.text,
            section=chunk.section,
        )
        for chunk in chunks
    ]

    if progress:
        progress("embedding", 65, "正在生成向量")
    vectors = embedding_client.embed_texts([row["text"] for row in rows], embedding_config)
    if len(vectors) != len(rows):
        raise RuntimeError(
            f"向量条数与分块数不一致：分块 {len(rows)}，向量 {len(vectors)}"
        )
    for row, vector in zip(rows, vectors):
        row["vector"] = vector

    collection = milvus_client.ensure_collection()
    # 重投的任务会重跑到这里，先清掉上一次写的，避免同一文件在库里留两份
    milvus_client.delete_by_task(task_id)
    if progress:
        progress("indexing", 85, "正在写入索引")
    inserted = milvus_client.insert_rows(rows)

    log.info(
        "文档向量化完成：%s task_id=%s 类型=%s/%s 策略=%s 块=%d 集合=%s",
        filename,
        task_id,
        media_type,
        content_kind,
        options.strategy,
        inserted,
        collection,
    )
    return DocumentIndexResult(inserted, collection, options.strategy)
