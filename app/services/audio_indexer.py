"""
音频向量化：把 ASR 转写结果切成带时间点的块，用 bge-m3 转成向量写进 Milvus。

在 worker 里由 `import_task_service` 在解析成功之后调用，链路是：

    FunASR 转写（句子 + 绝对起止毫秒 + 说话人）
      -> transcript_chunker 按时间轴分块（间隔 / 重叠取自导入向导）
      -> embedding_client 调 bge-m3 换向量
      -> milvus_client 写入（每条都带 start_ms）

检索命中一条记录后，前端用 start_ms 就能把播放器 seek 到对应时间点。
检索本身不在本次范围内。
"""
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.core.config import settings
from app.services import embedding_client, embedding_router, milvus_client, transcript_chunker
from app.services.embedding_client import EmbeddingConfig
from app.services.transcript import TimelineChunk, TranscriptSegment

log = logging.getLogger(__name__)

# 音频写进去的 media_type / content_kind：正文全部来自语音转写
MEDIA_TYPE_AUDIO = milvus_client.MEDIA_TYPE_AUDIO
CONTENT_KIND = milvus_client.CONTENT_KIND_TRANSCRIPT


@dataclass
class IndexResult:
    """一次向量化入库的结果，只用于日志与上层回写。"""

    chunk_count: int
    collection: str
    rows: list[dict] = field(default_factory=list)
    vector_ids: list[int] = field(default_factory=list)


def is_configured(embedding_config: Optional[EmbeddingConfig] = None) -> bool:
    """三样都齐了才做向量化：总开关、向量化服务、向量库。

    embedding_config 是知识库（或模型中心默认）解析出的模型配置；没有它
    （模型中心没登记可用的向量模型）就当作没接向量化服务。任缺一样就跳过
    （记一条日志），不让「还没搭好向量服务」的环境导入不了音频。
    """
    return (
        settings.AUDIO_INDEX_ENABLED
        and embedding_client.is_configured(embedding_config)
        and milvus_client.is_configured()
    )


def _to_row(
    chunk: TimelineChunk,
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    permission: Optional[dict] = None,
) -> dict:
    """把一块转成 Milvus 的一行（vector 由调用方补上）。

    permission 是 permission_service.chunk_permission_from 整出的权限标签，
    None 时按默认值打标（默认租户 / 公开，等价旧语义）。
    """
    return milvus_client.build_row(
        kb_id=kb_id,
        task_id=task_id,
        filename=filename,
        media_type=MEDIA_TYPE_AUDIO,
        content_kind=CONTENT_KIND,
        chunk_index=chunk.index,
        start_ms=chunk.start_ms,
        end_ms=chunk.end_ms,
        text=chunk.text,
        speakers=",".join(chunk.speakers),
        **(permission or {}),
    )


def index_segments(
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    segments: list[TranscriptSegment],
    config: dict,
    progress: Optional[Callable[[str, int, str], None]] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
    permission: Optional[dict] = None,
) -> IndexResult:
    """把一个音频文件的转写结果向量化入库，返回写入的块数。

    任何一步失败都抛 RuntimeError：上层会把它落到任务的失败原因里，
    毕竟「解析成功但没进向量库」的任务看起来是成功的，最容易埋坑。
    """
    interval_sec, overlap_sec = transcript_chunker.options_from_config(config)
    chunks = transcript_chunker.chunk_by_timeline(
        segments,
        interval_sec=interval_sec,
        overlap_sec=overlap_sec,
        max_chars=settings.AUDIO_CHUNK_MAX_CHARS,
    )
    chunks = [c for c in chunks if c.text.strip()]
    if progress:
        progress("chunking", 50, "内容切分完成")
    if not chunks:
        log.info("转写结果里没有可向量化的正文，跳过：task_id=%s", task_id)
        return IndexResult(chunk_count=0, collection=settings.MILVUS_COLLECTION)

    if progress:
        progress("embedding", 65, "正在生成向量")
    vectors = embedding_router.embed_texts([c.text for c in chunks], embedding_config)
    if len(vectors) != len(chunks):
        raise RuntimeError(
            f"向量条数与分块数不一致：分块 {len(chunks)}，向量 {len(vectors)}"
        )

    # 向量已经过登记维度的校验，这里以实际长度为准选集合：不同知识库选了
    # 不同维度的模型，各自写进按维度分开的集合（见 milvus_client）
    dim = len(vectors[0])
    collection = milvus_client.ensure_collection(dim)
    # 重投的任务会重跑到这里，先清掉上一次写的，避免同一文件在库里留两份。
    # 只清 audio 这一类：音视频 / 文档共用集合，若按 task_id 无条件清空会把
    # 同一任务后面才写的 document 行也删掉（见 milvus_client.delete_by_task）
    milvus_client.delete_by_task(
        task_id, dim, media_types=[milvus_client.MEDIA_TYPE_AUDIO]
    )

    rows = []
    for chunk, vector in zip(chunks, vectors):
        row = _to_row(chunk, kb_id=kb_id, task_id=task_id, filename=filename, permission=permission)
        row["vector"] = vector
        rows.append(row)

    if progress:
        progress("indexing", 85, "正在写入索引")
    vector_ids = milvus_client.insert_rows_with_ids(rows)
    inserted = len(vector_ids)
    log.info(
        "音频向量化完成：%s task_id=%s 块=%d 间隔=%ss 重叠=%ss 集合=%s",
        filename,
        task_id,
        inserted,
        interval_sec,
        overlap_sec,
        collection,
    )
    chunk_rows = [
        {key: value for key, value in row.items() if key != "vector"}
        for row in rows
    ]
    return IndexResult(
        chunk_count=inserted,
        collection=collection,
        rows=chunk_rows,
        vector_ids=vector_ids,
    )
