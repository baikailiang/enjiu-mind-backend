"""
Haystack Document 与 Milvus 记录之间的互转。

约定：**Document.meta 就是 Milvus 的一行**（除了 vector），`Document.content`
就是那一行的 text。这样入库组件不需要再做一次字段映射——写库时把
`{**doc.meta, "vector": doc.embedding}` 交给 `milvus_client.insert_rows` 即可，
字段名与截断口径始终由 `milvus_client.build_row` 一处说了算。

检索侧额外补一个 `start_time`（秒，浮点）：库里存的是毫秒整数，
前端播放器要的是秒，转换放在这里一次做掉，免得每个调用方各转一遍。
"""
from typing import Any, Optional

from haystack import Document

from app.services import milvus_client

# 音视频才有播放定位；文档 / 图片的 start_ms 恒为 0，没有跳转这回事
_TIMED_MEDIA_TYPES = (
    milvus_client.MEDIA_TYPE_AUDIO,
    milvus_client.MEDIA_TYPE_VIDEO,
)


def has_playback_position(media_type: object) -> bool:
    """这条记录是不是「能跳转播放」的那种（音频 / 视频）。"""
    return str(media_type or "") in _TIMED_MEDIA_TYPES


def _ms_to_seconds(value: object) -> Optional[float]:
    """毫秒转秒，保留一位小数（播放器 seek 用不到更细的精度）。"""
    try:
        return round(int(value) / 1000, 1)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def row_to_document(row: dict, *, score: Optional[float] = None) -> Document:
    """Milvus 的一行 -> Haystack Document。

    音视频会额外带上 `start_time` / `end_time`（秒）：前端拿 start_time
    就能把播放器精确跳到这一段的开头。
    """
    meta: dict[str, Any] = {k: v for k, v in row.items() if k not in ("text", "vector")}
    if has_playback_position(row.get("media_type")):
        meta["start_time"] = _ms_to_seconds(row.get("start_ms"))
        meta["end_time"] = _ms_to_seconds(row.get("end_ms"))
    return Document(
        content=str(row.get("text") or ""),
        meta=meta,
        score=score if score is not None else row.get("score"),
    )


def to_document(
    *,
    kb_id: int,
    task_id: str,
    filename: str,
    media_type: str,
    content_kind: str,
    chunk_index: int,
    text: str,
    start_ms: int = 0,
    end_ms: int = 0,
    speakers: str = "",
    section: str = "",
    tenant_id: int = 0,
    owner_id: int = 0,
    scope_id: int = 0,
    visibility: str = "PUBLIC_TENANT",
) -> Document:
    """按 Milvus 的字段口径造一个待入库的 Document。

    字段名、类型、截断都交给 `milvus_client.build_row`——入库路径与 worker 现有的
    那条共用同一个行构造器，不存在两套字段映射各自漂移的可能。
    """
    row = milvus_client.build_row(
        kb_id=kb_id,
        task_id=task_id,
        filename=filename,
        media_type=media_type,
        content_kind=content_kind,
        chunk_index=chunk_index,
        start_ms=start_ms,
        end_ms=end_ms,
        text=text,
        speakers=speakers,
        section=section,
        tenant_id=tenant_id,
        owner_id=owner_id,
        scope_id=scope_id,
        visibility=visibility,
    )
    return row_to_document(row)


def document_to_row(document: Document) -> dict:
    """待入库的 Document -> Milvus 的一行（含 vector）。"""
    if not document.embedding:
        raise RuntimeError(
            "Document 还没有向量，先过一遍 BgeM3DocumentEmbedder 再写库"
        )
    row = {
        key: value
        for key, value in document.meta.items()
        # start_time / end_time 是给前端看的派生字段，库里没有这两列
        if key not in ("start_time", "end_time", "id", "score")
    }
    row["text"] = document.content or ""
    row["vector"] = list(document.embedding)
    return row
