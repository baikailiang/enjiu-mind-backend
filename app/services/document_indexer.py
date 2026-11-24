"""
文档 / 图片向量化：把解析出来的 Markdown 正文切块，向量化后写进 Milvus。

在 worker 里由 `import_task_service` 在解析成功之后调用，链路是：

    document_parser（docling 解析 / OCR / 纯文本直读）-> Markdown 正文
      -> text_chunker 按向导的切分策略分块（自动 / 语义 / 结构）
      -> 按模型来源路由向量化（见 `_embed_texts`）：知识库选的智谱模型走
         zhipu_embedding_client、阿里云百炼走 dashscope_embedding_client，
         其余（本地部署、别家厂商）走 embedding_client 的通用 OpenAI 兼容接口
      -> milvus_client 写入

其中「语义切分」会用向量找语义边界，所以分块这一步内部还会先做一轮向量化
（见 `_semantic_embedder`）：导入会因此变慢，向量模型来自第三方厂商时还会按量计费。

与音视频写同一个集合，靠 media_type 区分：
- `document`：PDF / Word / PPT / Excel / HTML / Markdown / CSV / 纯文本，
  正文是文档里本来就有的文字，content_kind 记 `text`；
- `image`：整个文件就是一张图，正文全部来自 OCR，content_kind 记 `ocr`。

文档没有播放时间点，start_ms / end_ms 一律为 0；命中后靠 `section`
（标题路径）和 `chunk_index` 定位在文档的哪一节。检索本身不在本次范围内。
"""
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.core.config import settings
from app.services import embedding_client, embedding_router, milvus_client, text_chunker
from app.services.embedding_client import EmbeddingConfig

log = logging.getLogger(__name__)


@dataclass
class DocumentIndexResult:
    """一次文档向量化入库的结果，只用于日志与上层回写。"""

    chunk_count: int
    collection: str
    strategy: str
    # 分块管理落库用：去掉 vector 后的 Milvus 行 + 对应的主键
    rows: list[dict] = field(default_factory=list)
    vector_ids: list[int] = field(default_factory=list)
    # 切分质量摘要（策略、表格完整率、回落原因等），写进任务结果供前端展示
    quality: dict = field(default_factory=dict)


def is_configured(embedding_config: Optional[EmbeddingConfig] = None) -> bool:
    """三样都齐了才做向量化：总开关、向量化服务、向量库。

    embedding_config 是知识库（或模型中心默认）解析出的模型配置；没有它
    （模型中心没登记可用的向量模型）就当作没接向量化服务。任缺一样就跳过
    （记一条日志），不让「还没搭好向量服务」的环境导入不了文档。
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


def _semantic_embedder(
    options: text_chunker.ChunkOptions,
    embedding_config: Optional[EmbeddingConfig],
    progress: Optional[Callable[[str, int, str], None]],
) -> Optional[text_chunker.Embedder]:
    """语义切分要用的向量接口；不该用时返回 None，分块那边会按结构打包。

    只有「auto / semantic + 开关打开 + 配了向量服务」才给；auto 最终会不会真的
    用上由文档画像决定，给了也不会白算。这一轮向量化是为了找语义边界额外做的：
    导入会变慢；向量模型若来自第三方厂商，这一轮同样按量计费。所以留了
    `SEMANTIC_CHUNK_EMBEDDING` 这个开关，出问题能一键关掉、不用发版。
    """
    if options.strategy == text_chunker.STRATEGY_STRUCTURE:
        return None
    if not settings.SEMANTIC_CHUNK_EMBEDDING:
        log.debug("语义边界的向量计算已关闭（SEMANTIC_CHUNK_EMBEDDING），按结构打包")
        return None
    if not embedding_client.is_configured(embedding_config):
        return None

    def embed(texts: list[str]) -> list[list[float]]:
        # 这一轮快慢取决于向量服务的往返，进度条不能一直停在「内容切分」之前
        if progress:
            progress("chunking", 45, f"正在分析语义边界（{len(texts)} 个单元）")
        # 与入库那轮走同一条路由：语义边界算相似度用的向量也必须和库里同源
        return embedding_router.embed_texts(texts, embedding_config)

    return embed


def index_markdown(
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    markdown: str,
    config: dict,
    progress: Optional[Callable[[str, int, str], None]] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
    qa_pairs: Optional[list] = None,
    permission: Optional[dict] = None,
) -> DocumentIndexResult:
    """把一份文档（或图片 OCR 结果）的正文向量化入库，返回写入的块数。

    qa_pairs 非空时走问答对那条路：**一组问答一块**，不经过普通切分——
    问答对本来就是完整的检索单元，切开只会让问题留在这一块、答案跑到下一块。

    任何一步失败都抛 RuntimeError：上层会把它落到任务的失败原因里，
    毕竟「解析成功但没进向量库」的任务看起来是成功的，最容易埋坑。
    """
    quality: dict = {}
    if qa_pairs:
        from app.services import qa_document

        chunks = qa_document.chunk_pairs(qa_pairs)
        strategy = qa_document.RESULT_STRATEGY_LABEL
    else:
        options = text_chunker.options_from_config(config)
        plan = text_chunker.plan_chunks(
            markdown,
            options,
            embedder=_semantic_embedder(options, embedding_config, progress),
        )
        chunks = plan.chunks
        strategy = plan.strategy
        quality = plan.quality.to_dict()

    if progress:
        progress("chunking", 50, "内容切分完成")
    if not chunks:
        log.info("文档没有可向量化的正文，跳过：task_id=%s", task_id)
        return DocumentIndexResult(
            0, settings.MILVUS_COLLECTION, strategy, quality=quality
        )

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
            # 权限标签与任务行同源：检索前置过滤按它剪掉无权数据
            **(permission or {}),
        )
        for chunk in chunks
    ]

    if progress:
        progress("embedding", 65, "正在生成向量")
    vectors = embedding_router.embed_texts(
        [row["text"] for row in rows], embedding_config
    )
    if len(vectors) != len(rows):
        raise RuntimeError(
            f"向量条数与分块数不一致：分块 {len(rows)}，向量 {len(vectors)}"
        )
    for row, vector in zip(rows, vectors):
        row["vector"] = vector

    # 向量已经过登记维度的校验，这里以实际长度为准选集合：不同知识库选了
    # 不同维度的模型，各自写进按维度分开的集合（见 milvus_client）
    dim = len(vectors[0])
    collection = milvus_client.ensure_collection(dim)
    # 重投的任务会重跑到这里，先清掉上一次写的，避免同一文件在库里留两份。
    # 只清 document / image 两类（本索引器负责的就是这两类，见 resolve_media_type）：
    # 音视频 / 文档共用集合，若按 task_id 无条件清空会把同一任务刚写进去的
    # audio / video 行整批删掉（见 milvus_client.delete_by_task）
    milvus_client.delete_by_task(
        task_id,
        dim,
        media_types=[
            milvus_client.MEDIA_TYPE_DOCUMENT,
            milvus_client.MEDIA_TYPE_IMAGE,
        ],
    )
    if progress:
        progress("indexing", 85, "正在写入索引")
    vector_ids = milvus_client.insert_rows_with_ids(rows)
    inserted = len(vector_ids)

    log.info(
        "文档向量化完成：%s task_id=%s 类型=%s/%s 策略=%s 块=%d 集合=%s",
        filename,
        task_id,
        media_type,
        content_kind,
        strategy,
        inserted,
        collection,
    )
    chunk_rows = [
        {key: value for key, value in row.items() if key != "vector"}
        for row in rows
    ]
    # 父块正文只落 MySQL，不写 Milvus（Milvus 行已在上面的 insert 用完）
    for chunk_row, chunk in zip(chunk_rows, chunks):
        chunk_row["parent_content"] = chunk.parent_text
    return DocumentIndexResult(
        inserted, collection, strategy, chunk_rows, vector_ids, quality
    )
