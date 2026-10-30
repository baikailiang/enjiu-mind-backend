"""
视频向量化：把一个视频的转写文案与画面描述都切成带时间点的块，
用 bge-m3 转成向量写进 Milvus。

在 worker 里由 `import_task_service` 在解析成功之后调用，链路是：

    video_processor（FunASR 转写 +（深度模式）FFmpeg 抽帧与厂商多模态 API 描述画面）
      -> transcript_chunker 按时间轴分块（间隔 / 重叠取自导入向导）
      -> embedding_client 调 bge-m3 换向量（画面描述也是文本，同一个模型）
      -> milvus_client 写入（每条都带 start_ms）

文案块与画面块写进同一个集合，用 content_kind 区分：
检索命中任意一条，start_ms 就是播放器该跳过去的时间点。
画面描述之所以也走 bge-m3 而不是多模态向量，是为了让它和文案落在同一个向量
空间里——用户输入的是文字，一次检索就能同时命中「谁在说什么」和「画面上有什么」。

极速模式（纯文案）只有文案块；深度模式（文案 + 画面）两种都有。
检索本身不在本次范围内。
"""
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

from app.core.config import settings
from app.services import embedding_client, embedding_router, milvus_client, transcript_chunker
from app.services.embedding_client import EmbeddingConfig
from app.services.transcript import TimelineChunk, TranscriptSegment, VisualShot

log = logging.getLogger(__name__)

MEDIA_TYPE_VIDEO = milvus_client.MEDIA_TYPE_VIDEO


@dataclass
class VideoIndexResult:
    """一次视频向量化入库的结果，只用于日志与上层回写。"""

    transcript_chunks: int
    visual_chunks: int
    collection: str
    rows: list[dict] = field(default_factory=list)
    vector_ids: list[int] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.transcript_chunks + self.visual_chunks


def is_configured(embedding_config: Optional[EmbeddingConfig] = None) -> bool:
    """三样都齐了才做向量化：总开关、向量化服务、向量库。

    embedding_config 是知识库（或模型中心默认）解析出的模型配置；没有它
    （模型中心没登记可用的向量模型）就当作没接向量化服务。任缺一样就跳过
    （记一条日志），不让「还没搭好向量服务」的环境导入不了视频。
    """
    return (
        settings.VIDEO_INDEX_ENABLED
        and embedding_client.is_configured(embedding_config)
        and milvus_client.is_configured()
    )


def _transcript_rows(
    chunks: list[TimelineChunk],
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    permission: Optional[dict] = None,
) -> list[dict]:
    """转写文案的块 -> 待写入的行。permission 为权限标签（None 按默认公开）。"""
    return [
        milvus_client.build_row(
            kb_id=kb_id,
            task_id=task_id,
            filename=filename,
            media_type=MEDIA_TYPE_VIDEO,
            content_kind=milvus_client.CONTENT_KIND_TRANSCRIPT,
            chunk_index=chunk.index,
            start_ms=chunk.start_ms,
            end_ms=chunk.end_ms,
            text=chunk.text,
            speakers=",".join(chunk.speakers),
            **(permission or {}),
        )
        for chunk in chunks
    ]


def _visual_rows(
    shots: list[VisualShot],
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    permission: Optional[dict] = None,
) -> list[dict]:
    """画面描述 -> 待写入的行。

    画面描述本身就是按时间窗口产出的（见 video_processor），已经是一块一条，
    不用再过 transcript_chunker；chunk_index 在画面这一路里单独从 0 计。
    """
    return [
        milvus_client.build_row(
            kb_id=kb_id,
            task_id=task_id,
            filename=filename,
            media_type=MEDIA_TYPE_VIDEO,
            content_kind=milvus_client.CONTENT_KIND_VISUAL,
            chunk_index=index,
            start_ms=shot.start_ms,
            end_ms=shot.end_ms,
            text=shot.text,
            **(permission or {}),
        )
        for index, shot in enumerate(shots)
    ]


def index_video(
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    segments: list[TranscriptSegment],
    shots: list[VisualShot],
    config: dict,
    progress: Optional[Callable[[str, int, str], None]] = None,
    embedding_config: Optional[EmbeddingConfig] = None,
    permission: Optional[dict] = None,
) -> VideoIndexResult:
    """把一个视频的文案与画面描述向量化入库，返回各自写入的块数。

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
    valid_shots = [s for s in shots if s.text.strip()]
    if progress:
        progress("chunking", 50, "内容切分完成")

    rows = _transcript_rows(
        chunks, kb_id=kb_id, task_id=task_id, filename=filename, permission=permission
    ) + _visual_rows(
        valid_shots, kb_id=kb_id, task_id=task_id, filename=filename, permission=permission
    )
    if not rows:
        log.info("视频没有可向量化的正文与画面描述，跳过：task_id=%s", task_id)
        return VideoIndexResult(0, 0, settings.MILVUS_COLLECTION)

    # 文案与画面一起送去向量化：同一个模型、同一批请求，少几个来回
    if progress:
        progress("embedding", 65, "正在生成向量")
    vectors = embedding_router.embed_texts([row["text"] for row in rows], embedding_config)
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
    # 只清 video 这一类：音视频 / 文档共用集合，若按 task_id 无条件清空会把
    # 同一任务后面才写的 document 行也删掉（见 milvus_client.delete_by_task）
    milvus_client.delete_by_task(
        task_id, dim, media_types=[milvus_client.MEDIA_TYPE_VIDEO]
    )
    if progress:
        progress("indexing", 85, "正在写入索引")
    vector_ids = milvus_client.insert_rows_with_ids(rows)

    result = VideoIndexResult(
        transcript_chunks=len(chunks),
        visual_chunks=len(valid_shots),
        collection=collection,
        rows=[
            {key: value for key, value in row.items() if key != "vector"}
            for row in rows
        ],
        vector_ids=vector_ids,
    )
    log.info(
        "视频向量化完成：%s task_id=%s 文案块=%d 画面块=%d 间隔=%ss 重叠=%ss 集合=%s",
        filename,
        task_id,
        result.transcript_chunks,
        result.visual_chunks,
        interval_sec,
        overlap_sec,
        collection,
    )
    return result
