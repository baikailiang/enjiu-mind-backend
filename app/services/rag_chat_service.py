"""多模态 RAG 问答服务：召回 -> Citation 组装 -> 引用注入 -> 流式作答。

只做只读检索与提示词组装，不碰任何入库链路（向量写入仍在 worker 的导入路径里）。
检索复用 `app/haystack/pipelines.search`（它再走 `milvus_client.search`），
作答复用共享 LLM 调用层的 `chat_completion` 流式调用（含三家 SDK 分支与
OpenAI 兼容 SSE 解析），本模块只负责把两边接起来并补齐 Citation 协议。

返回给前端的 `media_url` 是相对路径（`/api/v1/chat/media/{task_id}`）：播放地址
由前端拼上 API 站点地址与一次性携带的 JWT query 参数——后端不知道自己的公网
地址，token 也不该经后端日志中转。
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from array import array
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ai_model import DEPLOY_TYPE_LOCAL, MODEL_TYPE_LLM
from app.services import ai_model_service, vlm_client

log = logging.getLogger(__name__)

# 媒体播放地址前缀（相对路径，前端拼接站点地址与鉴权 token）
MEDIA_URL_PREFIX = "/api/v1/chat/media"

# 无命中 / 无可用资料时的兜底话术：直接短路返回，绝不带着空上下文去问大模型
NO_SOURCE_REPLY = (
    "知识库中没有检索到与这个问题相关的内容。\n\n"
    "可以尝试：\n1. 换个说法或用更具体的关键词描述问题；\n"
    "2. 确认相关文档已经导入并完成向量化；\n"
    "3. 在上方切换到正确的知识库再提问。"
)

_MEDIA_DOC_TYPES = frozenset({"audio", "video"})
_PDF_SUFFIX = ".pdf"

# 文件扩展名 -> MIME 类型。媒体端点按它 inline 返回，浏览器才能直接播放；
# 认不出的扩展名一律按二进制流返回（浏览器自己嗅探）
MIME_BY_SUFFIX: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".wma": "audio/x-ms-wma",
}


@dataclass
class SourceReference:
    """一条引用源的标准元数据（前端角标、溯源面板、播放器都吃这个结构）。"""

    chunk_id: str
    doc_id: str
    doc_name: str
    doc_type: str  # 'text' | 'pdf' | 'audio' | 'video'
    score: float
    # 前端引用面板展示的预览（表格按行边界截断，不是完整正文）
    snippet: str
    # 完整正文 / 父块：只用于拼大模型资料块，不进入前端引用 payload
    full_content: str = ""
    parent_content: str = ""
    # 文本 / 文档特有（page_number 现有分块没有，恒为 None，前端降级用 section）
    page_number: Optional[int] = None
    paragraph_index: Optional[int] = None
    # 切片序号：前端按需拉完整切片时使用
    chunk_index: Optional[int] = None
    section: str = ""
    # 音视频特有
    media_url: Optional[str] = None
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    formatted_time: Optional[str] = None
    # 补充信息
    content_kind: str = ""
    speakers: str = ""
    kb_id: Optional[int] = None
    # 预览是否被截断 / 完整正文长度 / 表格数据行数（非表格为 None）
    snippet_truncated: bool = False
    total_chars: int = 0
    table_rows: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "doc_id": self.doc_id,
            "doc_name": self.doc_name,
            "doc_type": self.doc_type,
            "score": self.score,
            "snippet": self.snippet,
            "page_number": self.page_number,
            "paragraph_index": self.paragraph_index,
            "chunk_index": self.chunk_index,
            "section": self.section,
            "media_url": self.media_url,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "formatted_time": self.formatted_time,
            "content_kind": self.content_kind,
            "speakers": self.speakers,
            "kb_id": self.kb_id,
            "snippet_truncated": self.snippet_truncated,
            "total_chars": self.total_chars,
            "table_rows": self.table_rows,
        }


def format_timecode(seconds: Optional[float]) -> Optional[str]:
    """秒数 -> `MM:SS` / `H:MM:SS` 标签（向下取整：125.5s 显示 02:05）。

    非法输入（None / 非数字 / NaN / ±inf）返回 None。
    """
    if seconds is None:
        return None
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return None
    # float('inf') 能通过 float()，但 int(inf) 会抛 OverflowError；NaN 转 int 也不可用。
    # 存量脏数据 / 上游计算失误都可能给出非有限值，这里按非法处理直接返回 None
    if not math.isfinite(value):
        return None
    total = max(0, int(value))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def doc_type_of(media_type: Optional[str], filename: str) -> str:
    """Milvus 的 media_type -> 前端展示的 doc_type。

    document 按扩展名细分成 pdf / text（pdf 能显示页码占位、text 显示段落），
    image（OCR 文本）并入 text。

    media_type 先归一化（去空白 + 转小写）再判定：库里若存的是 `AUDIO` 这类
    大写值，原样比较会判成非媒体类型，音视频的时间戳与播放信息就丢了。
    """
    normalized = str(media_type or "").strip().lower()
    if normalized in _MEDIA_DOC_TYPES:
        return normalized
    if filename and filename.lower().endswith(_PDF_SUFFIX):
        return "pdf"
    return "text"


def _as_float(value: Any) -> Optional[float]:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


# Markdown 表格分隔行：| --- | :---: |
_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")


def _table_block(
    text: str,
) -> Optional[tuple[list[str], list[str], list[str]]]:
    """找到第一段 Markdown 表格。

    返回（表格前文本行、表格行（表头+分隔+数据行）、表格后文本行）。
    表格前允许有标题 / 表名 / 说明文字。
    """
    lines = text.splitlines()
    for index in range(len(lines) - 1):
        if not lines[index].lstrip().startswith("|"):
            continue
        if not _TABLE_SEPARATOR_RE.match(lines[index + 1]):
            continue
        end = index + 2
        while end < len(lines) and lines[end].lstrip().startswith("|"):
            end += 1
        return lines[:index], lines[index:end], lines[end:]
    return None


def _table_prefix(prefix_lines: list[str], limit: int = 300) -> tuple[str, bool]:
    """表格前的标题/说明：太长时保留离表格最近的一段，不从行中间截。"""
    text = "\n".join(prefix_lines).strip()
    if not text:
        return "", False
    if len(text) <= limit:
        return text, False
    tail = text[-limit:]
    newline = tail.find("\n")
    if newline >= 0:
        tail = tail[newline + 1 :]
    return "…" + tail, True


def build_table_preview(
    text: str,
    *,
    max_rows: int,
    max_chars: int,
) -> Optional[tuple[str, int, bool]]:
    """表格切片预览：保留标题/表头，数据行按整行截断。

    返回（预览文本、数据行总数、是否截断）；不是表格时返回 None。
    max_rows=0 表示不限行数，只受 max_chars 约束（给模型上下文用）。
    """
    block = _table_block(text)
    if block is None:
        return None
    prefix_lines, table_lines, suffix_lines = block
    if len(table_lines) < 2:
        return None

    prefix, prefix_truncated = _table_prefix(prefix_lines)
    header, separator, rows = table_lines[0], table_lines[1], table_lines[2:]

    selected: list[str] = []
    size = len(header) + len(separator) + 2
    for row in rows:
        if max_rows > 0 and len(selected) >= max_rows:
            break
        cost = len(row) + 1
        if selected and size + cost > max_chars:
            break
        selected.append(row)
        size += cost
    # 表头很宽时也要至少保留一行数据，否则又会退化成「只有表头」
    if rows and not selected:
        selected.append(rows[0])
        size += len(rows[0]) + 1

    total_rows = len(rows)
    shown_rows = len(selected)
    truncated = (
        prefix_truncated
        or shown_rows < total_rows
        or bool("\n".join(suffix_lines).strip())
    )
    parts = [prefix] if prefix else []
    parts.extend([header, separator, *selected])
    body = "\n".join(parts)
    if truncated:
        body += f"\n（表格共 {total_rows} 行，已展示前 {shown_rows} 行）"
    return body, total_rows, truncated


def _truncate_text(text: str, limit: int) -> tuple[str, bool]:
    """普通文本按段落 / 句子边界截断；实在找不到边界才硬截。"""
    if len(text) <= limit:
        return text, False
    cut = text[:limit]
    for separator in ("\n\n", "\n", "。", "！", "？", "；", ". ", "，"):
        index = cut.rfind(separator)
        if index >= int(limit * 0.6):
            cut = cut[: index + len(separator)]
            break
    return cut.rstrip() + "…", True


def build_source_preview(text: str) -> tuple[str, Optional[int], bool]:
    """引用源预览：表格按行边界，普通文本按段落/句子边界。

    返回（预览、表格数据行数、是否截断）。表格行数为 None 表示不是表格。
    """
    table = build_table_preview(
        text,
        max_rows=max(1, settings.RAG_CHAT_TABLE_PREVIEW_ROWS),
        max_chars=max(200, settings.RAG_CHAT_TABLE_PREVIEW_CHARS),
    )
    if table is not None:
        return table
    preview, truncated = _truncate_text(
        text, max(100, settings.RAG_CHAT_SNIPPET_CHARS)
    )
    return preview, None, truncated


def build_evidence_text(source: SourceReference, budget: int) -> tuple[str, bool]:
    """拼给模型的单条资料正文：表格按行边界，普通文本带上所属小节。"""
    limit = max(200, int(budget))
    text = source.full_content or source.snippet
    table = build_table_preview(text, max_rows=0, max_chars=limit)
    if table is not None:
        return table[0], table[2]

    body = text
    parent = (source.parent_content or "").strip()
    if parent and parent not in body:
        body = f"{body}\n\n所属上下文：{parent}"
    return _truncate_text(body, limit)


def hit_to_source(hit: dict[str, Any]) -> SourceReference:
    """Milvus 命中行 -> 标准 SourceReference。

    对存量数据容错：音视频的时间戳缺失时 start_time 保持 None，前端从 00:00 开始
    播放；**为 0 时保留 0.0**（0 是合法的播放起点，前端可跳到 00:00）。文档命中的
    start_ms / end_ms 恒为 0，那不是时间点，一律置 None（否则前端会当成可跳转）。
    score 缺失按 0 处理。
    """
    # media_type 归一化：库里若存的是 `AUDIO` 这类大写值，不归一化会被判成文本，
    # 时间戳与播放信息全丢（见 doc_type_of 的同名归一化）
    media_type = str(hit.get("media_type") or "document").strip().lower()
    filename = str(hit.get("filename") or "未知文件")
    task_id = str(hit.get("task_id") or "")
    chunk_index = hit.get("chunk_index")

    start_time = _as_float(hit.get("start_time"))
    end_time = _as_float(hit.get("end_time"))
    # 文档命中的 start_ms/end_ms 恒为 0：那不是时间点，别发给前端造成「可跳转」的错觉
    is_media = media_type in _MEDIA_DOC_TYPES
    if not is_media:
        start_time, end_time = None, None

    media_url = f"{MEDIA_URL_PREFIX}/{task_id}" if (is_media and task_id) else None
    full_text = str(hit.get("text") or "")
    parent_text = str(hit.get("parent_text") or "")
    # 前端只拿预览：表格按行边界截断（避免宽表只剩表头），普通文本按段落/句子边界。
    # 完整正文与父块留在 SourceReference 内部，只用于拼大模型资料块。
    snippet, table_rows, snippet_truncated = build_source_preview(full_text)

    start_label = format_timecode(start_time)
    end_label = format_timecode(end_time)
    formatted_time = (
        f"{start_label} - {end_label}"
        if start_label and end_label
        else (start_label if start_label else None)
    )

    return SourceReference(
        chunk_id=str(hit.get("id") or f"{task_id}:{chunk_index}"),
        doc_id=task_id,
        doc_name=filename,
        doc_type=doc_type_of(media_type, filename),
        score=round(_as_float(hit.get("score")) or 0.0, 4),
        snippet=snippet,
        full_content=full_text,
        parent_content=parent_text,
        # 现有分块没有页码（docling 只给标题路径），显式给 None 让前端走降级展示
        page_number=None,
        paragraph_index=int(chunk_index) if isinstance(chunk_index, (int, float)) else None,
        chunk_index=int(chunk_index) if isinstance(chunk_index, (int, float)) else None,
        section=str(hit.get("section") or ""),
        media_url=media_url,
        start_time=start_time if is_media else None,
        end_time=end_time if is_media else None,
        formatted_time=formatted_time if is_media else None,
        content_kind=str(hit.get("content_kind") or ""),
        speakers=str(hit.get("speakers") or ""),
        kb_id=hit.get("kb_id"),
        snippet_truncated=snippet_truncated,
        total_chars=len(full_text),
        table_rows=table_rows,
    )


def attach_parent_context(db: Any, hits: list[dict[str, Any]]) -> None:
    """给文档 / 图片命中补父块正文（MySQL 里随子块保存）。

    音视频没有父块；老数据 parent_content 为空时保持子块，不影响检索。
    """
    from sqlalchemy import select

    from app.models.knowledge_chunk import KnowledgeChunk

    cache: dict[tuple[str, int], str] = {}
    for hit in hits:
        media_type = str(hit.get("media_type") or "document").strip().lower()
        if media_type not in ("document", "image"):
            continue
        task_id = str(hit.get("task_id") or "")
        chunk_index = hit.get("chunk_index")
        if not task_id or not isinstance(chunk_index, (int, float)):
            continue
        key = (task_id, int(chunk_index))
        if key not in cache:
            cache[key] = (
                db.scalar(
                    select(KnowledgeChunk.parent_content)
                    .where(
                        KnowledgeChunk.task_id == task_id,
                        KnowledgeChunk.chunk_index == int(chunk_index),
                    )
                    .limit(1)
                )
                or ""
            )
        hit["parent_text"] = cache[key]


_TRANSCRIPT_MEDIA_TYPES = frozenset({"audio", "video"})
_TRANSCRIPT_TIME_RE = re.compile(r"^\s*\[(\d{1,3}):(\d{2}):(\d{2})\]\s*(.*)$")
_TRANSCRIPT_MATCH_MIN_SCORE = 0.2
# 句子开始时间可能比块边界早不到一秒（Markdown 时间戳截断到整秒），
# 候选句筛选留一点边界余量，避免刚好跨在块边界上的第一句被漏掉
_TRANSCRIPT_TIME_TOLERANCE = 0.6
# 语义接近时，字面分至少差这么多才认为“字面证据”足以改变选择
_SEMANTIC_LEXICAL_TIE_GAP = 0.05
# 候选句向量按进程缓存，避免同一视频反复提问时重复调用向量服务。
# 只存向量、不存句子原文；键里带模型身份，换模型后不会复用旧空间的向量。
_SENTENCE_VECTOR_CACHE_MAX = 4096
_SENTENCE_VECTOR_CACHE: OrderedDict[tuple[str, str], Any] = OrderedDict()
_SENTENCE_VECTOR_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class _TranscriptCandidate:
    timestamp: float
    text: str
    normalized: str
    lexical: float


@dataclass(frozen=True)
class _AlignmentPlan:
    hit: dict[str, Any]
    lines: tuple[tuple[float, str], ...]
    chunk_end: float
    candidates: tuple[_TranscriptCandidate, ...]
    best_lexical: _TranscriptCandidate


def _transcript_lines_from_markdown(markdown: str) -> tuple[tuple[float, str], ...]:
    """从转写 Markdown 里取出「秒数 + 句子」列表，只解析正文区间。"""
    lines = markdown.splitlines()
    start = 0
    for index, line in enumerate(lines):
        if line.strip() in ("## 转写正文", "## 语音转写"):
            start = index + 1
            break
    end = len(lines)
    for index in range(start, len(lines)):
        if lines[index].startswith("## "):
            end = index
            break

    parsed: list[tuple[float, str]] = []
    for line in lines[start:end]:
        match = _TRANSCRIPT_TIME_RE.match(line)
        if not match:
            continue
        text = match.group(4).strip()
        text = re.sub(r"^说话人\s*\d+\s*[：:]\s*", "", text).strip()
        if not text:
            continue
        seconds = (
            int(match.group(1)) * 3600
            + int(match.group(2)) * 60
            + int(match.group(3))
        )
        parsed.append((float(seconds), text))
    return tuple(parsed)


@lru_cache(maxsize=128)
def _load_transcript_lines(task_id: str) -> tuple[tuple[float, str], ...]:
    """按任务读取转写时间轴；同一个任务只解析一次。"""
    try:
        from sqlalchemy import select

        from app.db.session import SessionLocal
        from app.models.import_task import KnowledgeImportTask
        from app.services import import_task_service

        with SessionLocal() as db:
            task = db.scalar(
                select(KnowledgeImportTask).where(
                    KnowledgeImportTask.task_id == task_id
                )
            )
        if task is None:
            return ()
        path = import_task_service.task_markdown_file(task)
        if path is None:
            return ()
        return _transcript_lines_from_markdown(
            path.read_text(encoding="utf-8", errors="ignore")
        )
    except Exception:  # noqa: BLE001 - 句级定位失败不能让整轮检索失败
        log.warning("RAG 句级定位读取转写失败：task_id=%s", task_id, exc_info=True)
        return ()


def _normalize_match_text(value: str) -> str:
    return re.sub(r"[^\w]+", "", (value or "").lower())


def _match_score(query: str, text: str) -> float:
    """查询词与句子的字面匹配分；中文按字符二元组计算，避免依赖分词器。"""
    if not query or not text:
        return 0.0
    if query in text:
        return 1.0
    query_grams = {query[index : index + 2] for index in range(len(query) - 1)}
    if not query_grams:
        query_chars = set(query)
        return (
            len(query_chars & set(text)) / len(query_chars) if query_chars else 0.0
        )
    text_grams = {text[index : index + 2] for index in range(len(text) - 1)}
    return len(query_grams & text_grams) / len(query_grams)


def _embedding_identity(config: Any) -> str:
    """向量缓存的身份：地址、模型名、维度都不同就不能复用。"""
    return "|".join(
        str(getattr(config, name, "") or "")
        for name in ("api_base", "model", "dimension")
    )


def _embedding_is_ready(config: Any) -> bool:
    return bool(
        config is not None
        and str(getattr(config, "api_base", "") or "").strip()
        and str(getattr(config, "model", "") or "").strip()
    )


def _sentence_vector_key(identity: str, text: str) -> tuple[str, str]:
    return identity, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cache_get_sentence_vector(key: tuple[str, str]) -> Any:
    with _SENTENCE_VECTOR_CACHE_LOCK:
        vector = _SENTENCE_VECTOR_CACHE.get(key)
        if vector is not None:
            _SENTENCE_VECTOR_CACHE.move_to_end(key)
        return vector


def _cache_put_sentence_vector(key: tuple[str, str], vector: Any) -> None:
    with _SENTENCE_VECTOR_CACHE_LOCK:
        _SENTENCE_VECTOR_CACHE[key] = vector
        _SENTENCE_VECTOR_CACHE.move_to_end(key)
        while len(_SENTENCE_VECTOR_CACHE) > _SENTENCE_VECTOR_CACHE_MAX:
            _SENTENCE_VECTOR_CACHE.popitem(last=False)


def _embed_texts_with_cache(
    texts: list[str], config: Any
) -> dict[str, Any]:
    """批量取向量，命中缓存的不再重复请求；任何失败返回已拿到的部分。"""
    unique_texts = list(dict.fromkeys(text for text in texts if text))
    if not unique_texts or not _embedding_is_ready(config):
        return {}

    identity = _embedding_identity(config)
    vector_by_text: dict[str, Any] = {}
    missing: list[str] = []
    for text in unique_texts:
        cached = _cache_get_sentence_vector(_sentence_vector_key(identity, text))
        if cached is None:
            missing.append(text)
        else:
            vector_by_text[text] = cached

    if not missing:
        return vector_by_text

    try:
        from app.services import embedding_router

        vectors = embedding_router.embed_texts(missing, config)
    except Exception:  # noqa: BLE001 - 语义精排失败时回退字面定位
        log.warning("RAG 句子向量化失败，回退到字面定位", exc_info=True)
        return vector_by_text
    if len(vectors) != len(missing):
        log.warning(
            "RAG 句子向量条数不一致：请求 %d 条，返回 %d 条",
            len(missing),
            len(vectors),
        )
        return vector_by_text

    for text, vector in zip(missing, vectors):
        if not vector:
            continue
        try:
            stored = array("f", (float(value) for value in vector))
        except (TypeError, ValueError):
            log.warning("RAG 句子向量格式非法，跳过该句的语义定位")
            continue
        _cache_put_sentence_vector(_sentence_vector_key(identity, text), stored)
        vector_by_text[text] = stored
    return vector_by_text


def _cosine(left: Any, right: Any) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = left_norm = right_norm = 0.0
    for a, b in zip(left, right):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0 or right_norm <= 0:
        return 0.0
    return dot / math.sqrt(left_norm * right_norm)


def _apply_transcript_alignment(
    hit: dict[str, Any],
    lines: tuple[tuple[float, str], ...],
    chosen: _TranscriptCandidate,
    chunk_end: float,
) -> None:
    """把命中块的时间改成选中句子的起点，并沿用原来的句末推算。"""
    next_timestamp = next(
        (timestamp for timestamp, _ in lines if timestamp > chosen.timestamp),
        None,
    )
    sentence_end = (
        next_timestamp
        if next_timestamp is not None
        and next_timestamp <= chunk_end + _TRANSCRIPT_TIME_TOLERANCE
        else chunk_end
    )
    if sentence_end <= chosen.timestamp:
        sentence_end = chunk_end

    hit["start_time"] = round(chosen.timestamp, 1)
    hit["end_time"] = round(sentence_end, 1)
    hit["start_ms"] = int(round(chosen.timestamp * 1000))


def _apply_lexical_fallback(plan: _AlignmentPlan) -> bool:
    """语义不可用时保持原有字面规则：达到原来的最低分才定位。"""
    if plan.best_lexical.lexical < _TRANSCRIPT_MATCH_MIN_SCORE:
        return False
    _apply_transcript_alignment(
        plan.hit, plan.lines, plan.best_lexical, plan.chunk_end
    )
    return True


def _select_semantic_candidate(
    plan: _AlignmentPlan,
    query_vector: Any,
    vector_by_text: dict[str, Any],
) -> Optional[_TranscriptCandidate]:
    """在块内候选句中选语义最相关的一句，语义接近时用字面分做 tie-break。"""
    scored: list[tuple[float, _TranscriptCandidate]] = []
    for candidate in plan.candidates:
        vector = vector_by_text.get(candidate.text)
        if vector is None:
            continue
        scored.append((_cosine(query_vector, vector), candidate))
    if not scored:
        return None

    scored.sort(key=lambda item: (-item[0], item[1].timestamp))
    top_semantic = scored[0][0]
    min_score = settings.RAG_SENTENCE_ALIGN_SEMANTIC_MIN_SCORE
    if top_semantic < min_score:
        return None

    margin = max(0.0, settings.RAG_SENTENCE_ALIGN_SEMANTIC_MARGIN)
    close = [
        (semantic, candidate)
        for semantic, candidate in scored
        if semantic >= min_score and top_semantic - semantic <= margin
    ]
    if len(close) <= 1:
        return close[0][1] if close else None

    # 人名、数字、原词这类证据字面分最可靠；语义难分时优先用它。
    by_lexical = sorted(
        close,
        key=lambda item: (-item[1].lexical, -item[0], item[1].timestamp),
    )
    if (
        by_lexical[0][1].lexical - by_lexical[1][1].lexical
        >= _SEMANTIC_LEXICAL_TIE_GAP
    ):
        return by_lexical[0][1]
    # 字面都有证据但打平（ASR 常把一句问话拆成前后两句）：取更早的一句，
    # 让用户先听到问题的上下文，而不是直接跳到后面的结论。
    if all(candidate.lexical > 0 for _, candidate in close):
        return min(close, key=lambda item: item[1].timestamp)[1]
    return scored[0][1]


def _align_hits_to_transcript(
    hits: list[dict[str, Any]],
    query: str,
    *,
    embedding_config: Any = None,
) -> list[dict[str, Any]]:
    """把命中的音视频转写块细化到块内最匹配的句子。

    第一层检索负责语义召回，这里负责块内定位：
    - 字面分达到快路径阈值，直接采用原来字面匹配的句子；
    - 否则用当前知识库的向量模型比较候选句，语义最相关且置信度足够时采用；
    - 语义不可用或置信度不够时，保留原来的字面兜底，最后才保留块级时间。
    `content_kind=visual` 的画面描述不参与这一步，仍使用窗口起点。
    """
    query_norm = _normalize_match_text(query)
    if not query_norm or not hits:
        return hits

    plans: list[_AlignmentPlan] = []
    for hit in hits:
        try:
            if str(hit.get("media_type") or "") not in _TRANSCRIPT_MEDIA_TYPES:
                continue
            if str(hit.get("content_kind") or "") != "transcript":
                continue
            task_id = str(hit.get("task_id") or "")
            if not task_id:
                continue
            lines = _load_transcript_lines(task_id)
            if not lines:
                continue

            chunk_start = _as_float(hit.get("start_time"))
            chunk_end = _as_float(hit.get("end_time"))
            if chunk_start is None or chunk_end is None:
                continue

            candidates: list[_TranscriptCandidate] = []
            for timestamp, text in lines:
                if not (
                    chunk_start - _TRANSCRIPT_TIME_TOLERANCE
                    <= timestamp
                    <= chunk_end + _TRANSCRIPT_TIME_TOLERANCE
                ):
                    continue
                normalized = _normalize_match_text(text)
                if not normalized:
                    continue
                candidates.append(
                    _TranscriptCandidate(
                        timestamp=timestamp,
                        text=text,
                        normalized=normalized,
                        lexical=_match_score(query_norm, normalized),
                    )
                )
            if not candidates:
                continue

            best_lexical = max(candidates, key=lambda item: item.lexical)
            plans.append(
                _AlignmentPlan(
                    hit=hit,
                    lines=lines,
                    chunk_end=chunk_end,
                    candidates=tuple(candidates),
                    best_lexical=best_lexical,
                )
            )
        except Exception:  # noqa: BLE001 - 单条命中失败不影响整轮检索
            log.debug(
                "RAG 句级定位失败：task_id=%s", hit.get("task_id"), exc_info=True
            )

    if not plans:
        return hits

    fast_score = max(0.0, settings.RAG_SENTENCE_ALIGN_LEXICAL_FAST_SCORE)
    pending: list[_AlignmentPlan] = []
    lexical_aligned = 0
    for plan in plans:
        best = plan.best_lexical
        if best.lexical >= fast_score or query_norm in best.normalized:
            _apply_transcript_alignment(plan.hit, plan.lines, best, plan.chunk_end)
            lexical_aligned += 1
        else:
            pending.append(plan)

    semantic_aligned = 0
    lexical_fallback = 0
    if (
        pending
        and settings.RAG_SENTENCE_ALIGN_SEMANTIC_ENABLED
        and _embedding_is_ready(embedding_config)
    ):
        texts = [query]
        for plan in pending:
            texts.extend(candidate.text for candidate in plan.candidates)
        vector_by_text = _embed_texts_with_cache(texts, embedding_config)
        query_vector = vector_by_text.get(query)
        if query_vector is not None:
            for plan in pending:
                try:
                    chosen = _select_semantic_candidate(
                        plan, query_vector, vector_by_text
                    )
                    if chosen is not None:
                        _apply_transcript_alignment(
                            plan.hit, plan.lines, chosen, plan.chunk_end
                        )
                        semantic_aligned += 1
                    elif _apply_lexical_fallback(plan):
                        lexical_fallback += 1
                except Exception:  # noqa: BLE001 - 单条语义定位失败不影响检索
                    log.warning(
                        "RAG 语义句级定位失败，回退字面定位：task_id=%s",
                        plan.hit.get("task_id"),
                        exc_info=True,
                    )
                    if _apply_lexical_fallback(plan):
                        lexical_fallback += 1
        else:
            lexical_fallback = sum(
                1 for plan in pending if _apply_lexical_fallback(plan)
            )
    else:
        lexical_fallback = sum(
            1 for plan in pending if _apply_lexical_fallback(plan)
        )

    block_fallback = (
        len(plans) - lexical_aligned - semantic_aligned - lexical_fallback
    )
    log.info(
        "RAG 句级定位：transcript=%d 字面=%d 语义=%d 字面回退=%d 块级=%d",
        len(plans),
        lexical_aligned,
        semantic_aligned,
        lexical_fallback,
        block_fallback,
    )
    return hits


def retrieve_hits(
    query: str,
    *,
    kb_id: Optional[int] = None,
    task_ids: Optional[list[str]] = None,
    top_k: Optional[int] = None,
    embedding_config: Any = None,
    permission: Optional[str] = None,
) -> list[dict[str, Any]]:
    """向量检索（同步，端点里放线程池跑）。失败抛异常，由端点转 SSE error 事件。

    permission 是当前用户钥匙包拼出的 Milvus 前置过滤表达式（Pre-filtering，
    相似度计算前就剪掉无权数据）；None 仅用于内部维护场景。

    结果按 settings.RAG_MIN_SCORE 过滤：Milvus 的 top_k 是「返回最像的 K 条」，
    哪怕全库都不相关也会硬凑出 K 条（实测无关问题也拿得到 0.32~0.38 的余弦）。
    不过滤的话，调用方的「无命中兜底」（NO_SOURCE_REPLY）永远触发不了，模型只能
    带着一堆噪声作答。函数签名与返回类型保持不变。
    """
    from app.haystack.pipelines import search as haystack_search

    hits = haystack_search(
        query,
        top_k=top_k if top_k is not None else settings.RAG_TOP_K,
        kb_id=kb_id,
        task_ids=task_ids,
        embedding_config=embedding_config,
        permission=permission,
    )
    min_score = settings.RAG_MIN_SCORE
    kept = [
        hit for hit in hits if (_as_float(hit.get("score")) or 0.0) >= min_score
    ]
    log.info(
        "RAG 检索相似度过滤：过滤前 %d 条 / 保留 %d 条（阈值 %.2f）",
        len(hits),
        len(kept),
        min_score,
    )
    _align_hits_to_transcript(
        kept, query, embedding_config=embedding_config
    )
    return kept


def retrieval_failure_detail(
    db: Session, *, kb_id: Optional[int], embedding_config: Any, raw: str
) -> str:
    """检索失败的 detail：补上「哪个知识库、哪个向量模型、哪个地址」。

    与导入路径同一个出发点（见 `import_task_service._vectorization_failure_message`）：
    只报一句「向量化服务不可达」时，用户分不清是**服务没启动**还是**配置指错了**，
    只能靠翻代码。前端会把 message 与 detail 一起显示，所以把上下文与出路放这里。

    注意这里**不改 message**（仍是「知识检索暂时不可用」这类概括），只把可操作信息
    放进 detail —— 判断「是不是配置问题」本身不可靠，不适合拿来做话术分支。
    """
    from app.services.embedding_client import unreachable_hint

    if kb_id is None:
        scope = "「全部知识库」检索"
    else:
        from app.services import knowledge_service

        kb = knowledge_service.get_by_id(db, kb_id)
        scope = f"知识库「{getattr(kb, 'name', None) or kb_id}」检索"
    hint = unreachable_hint(embedding_config)
    if embedding_config is None:
        # raw 只是同一句「到模型中心登记」的重复，拼上反而让用户看两遍
        return f"{scope}：{hint}"
    return f"{scope}：{hint}。原始错误：{raw}"


def resolve_kb_embedding(
    db: Session, kb_id: Optional[int], *, tenant_id: Optional[int] = None
) -> Any:
    """检索向量必须与库里的同源：按知识库解析向量模型配置。

    kb_id 为空（前端默认「全部知识库」提问）时，回落到**当前租户的默认向量模型**。
    以前这里对 kb_id is None 直接 return None，embedding_config 也就成了 None，
    下游 embedding_router 立刻抛「没有解析到向量模型」——「全部知识库」这个入口
    从根上不可用。租户默认模型也拿不到时仍返回 None，由上层照常报错（行为不变）。

    已知取舍：不同知识库可能各自登记了**不同**向量模型（维度也可能不同），而这里
    只能用租户默认模型算一个查询向量。它只能命中同模型 / 同维度的集合空间——
    「全部知识库」下选了别的模型的库可能检索不到。这是当前实现的取舍，不在这里解决。
    """
    try:
        if kb_id is None:
            record = ai_model_service.get_default_embedding_model(
                db, tenant_id=tenant_id
            )
        else:
            record = ai_model_service.resolve_kb_embedding_model(db, kb_id)
    except Exception:  # noqa: BLE001 - 知识库 / 模型解析失败时按默认向量配置检索
        log.warning(
            "解析知识库向量模型失败，按默认配置检索：kb_id=%s", kb_id, exc_info=True
        )
        return None
    if record is None:
        return None
    from app.services.embedding_client import config_from_model

    return config_from_model(record)


def resolve_chat_llm(
    db: Session, model_id: Optional[int] = None, *, tenant_id: Optional[int] = None
):
    """问答作答的大模型：模型中心「深度思考」记录 -> LlmConfig。

    默认与 RAG_LLM_MODEL 的匹配规则一致（指定模型名优先，其次默认记录）。
    `model_id` 给定时**优先用那一条** —— 导入向导的知识概览会让用户自己挑
    一个深度思考模型，不走全局默认。
    返回共享 LLM 调用层的 LlmConfig，直接喂给它的 chat_completion。

    `tenant_id` 决定归属：解析出的记录必须属于该租户或为平台级。调用方拿不到
    租户时传 None —— 这时只会命中平台级记录，不会落到某个组织的私有模型上。
    显式指定 `model_id` 的那条路径同样要过归属：不然传一个别组织的 id 就能用
    对方的接口地址与密钥作答（`ai_models.id` 是自增整数，可以直接枚举）。
    """
    from app.core.workflow_engine.executors.llm import LlmConfig

    record = None
    if model_id is not None:
        record = ai_model_service.get_by_id(db, model_id)
        # 指定的记录可能被删了 / 停用了 / 不属于本租户：回落到默认记录，
        # 不让概览因此失败，也不让它悄悄跨组织取用
        if record is not None and (
            record.model_type != MODEL_TYPE_LLM
            or not ai_model_service.usable_by(record, tenant_id)
            # 平台模型还要求本租户有有效授权（停用 / 未授权都回落默认记录）
            or not ai_model_service.is_model_usable(db, record, tenant_id)
        ):
            log.info("知识概览指定的模型不可用（id=%s），回落到默认记录", model_id)
            record = None
    if record is None:
        record = ai_model_service.resolve_registered_model(
            db,
            MODEL_TYPE_LLM,
            tenant_id=tenant_id,
            model_name=settings.RAG_LLM_MODEL.strip() or None,
        )

    if record is None:
        raise RuntimeError(
            "还没有可用的大语言模型：请到「学校管理端 → 模型」登记一个并设为默认"
        )
    if str(getattr(record, "deploy_type", "")) == DEPLOY_TYPE_LOCAL:
        # 学校自建的本地模型：地址 / 模型名 / 密钥都在登记记录里，走 OpenAI 兼容
        # 协议，不经过厂商目录与 VLM_<厂商>_* 环境变量
        return LlmConfig(
            provider="custom",
            model=record.model_name,
            api_base=record.api_base,
            api_key=record.api_key,
        )
    vendor = vlm_client.resolve_vendor(
        record.vendor, model=record.model_name, record=record
    )
    if not vendor.is_ready:
        missing = "、".join(vlm_client.missing_settings(vendor))
        raise RuntimeError(
            f"登记的「{record.name}」不完整（缺 {missing}），请先到「学校管理端 → 模型」补全"
        )
    return LlmConfig(
        provider=vendor.key,
        model=vendor.model,
        api_base=vendor.api_base,
        api_key=vendor.api_key,
    )


# 引用注入协议：回答里的 [n] 必须能对回资料编号。1~3 位数字：只认 1~2 位时，
# 资料编号到 100 以上（top_k 上限虽小，但历史 / 自定义路径可能超过 99）就识别不到
_CITATION_ANCHOR_RE = re.compile(r"\[(\d{1,3})\]")

SYSTEM_PROMPT = """你是企业知识库的多模态问答助手。请只依据下面编号的参考资料回答问题。

回答规则：
1. 只用参考资料作答，资料里没有的就直说「资料里没有提到」，不要编造。
2. 在陈述对应事实的句末标注引用序号，格式如「实训项目共 12 个[1]」；引用序号必须与参考资料编号一致，不要凭空编序号。
3. 参考资料里的音视频片段带有时间点，回答时可以自然引用（如「在 03:25 处讲到…[2]」）。
4. 用中文回答，条理清晰；能分点就分点，不要输出与问题无关的客套。
5. 不要在回答末尾重复罗列来源清单（界面上会单独展示）。
6. 历史对话只用于理解指代和上下文，不作为事实依据；事实必须来自本轮参考资料。"""


_QUERY_REWRITE_SYSTEM_PROMPT = """你是检索查询改写器。请根据最近的对话，把用户最后一句话改写成一个可以独立检索的问题。

要求：
1. 只输出改写后的问题，不要回答问题，不要解释，不要加引号；
2. 补全指代（它/这个/那个/上述/该）和省略的主语、对象；
3. 保留原文中的专有名词、数字、时间等关键信息；
4. 如果原问题已经独立完整，原样输出；
5. 不超过 200 字。"""


def build_context_block(
    sources: list[SourceReference],
    *,
    per_source_chars: Optional[int] = None,
) -> str:
    """把引用源编号拼成资料块。编号即角标序号，两端协议的唯一约定。

    每条资料按 `per_source_chars` 截断；表格走行边界截断并标注未展示的行数，
    不会出现「表格只剩表头」或截在行中间的情况。
    """
    budget = max(200, int(per_source_chars or settings.RAG_CHAT_SOURCE_CHARS))
    lines: list[str] = []
    for index, source in enumerate(sources, start=1):
        if source.doc_type in _MEDIA_DOC_TYPES:
            kind = "视频片段" if source.doc_type == "video" else "音频片段"
            origin = f"{kind} {source.formatted_time}" if source.formatted_time else kind
        elif source.page_number:
            origin = f"第 {source.page_number} 页"
        elif source.section:
            origin = f"章节「{source.section}」"
        else:
            origin = "文档"
        speaker = f"（说话人：{source.speakers}）" if source.speakers else ""
        body, _ = build_evidence_text(source, budget)
        lines.append(
            f"[{index}] 来源：{source.doc_name}（{origin}）{speaker}\n内容：{body}"
        )
    return "\n\n".join(lines)


def _per_source_budget(sources: list[SourceReference], query: str) -> int:
    """总 prompt 预算内给每条参考资料分多少字。

    固定预留 2000 字给 system / 问题 / 历史，剩余按来源数量均分；
    单条不超过 RAG_CHAT_SOURCE_CHARS，低于 600 字时按 600 兜底。
    """
    if not sources:
        return max(200, settings.RAG_CHAT_SOURCE_CHARS)
    reserve = 2000
    available = max(
        1000,
        settings.RAG_CHAT_PROMPT_MAX_CHARS
        - len(SYSTEM_PROMPT)
        - len(query)
        - reserve,
    )
    return max(
        600,
        min(settings.RAG_CHAT_SOURCE_CHARS, available // len(sources)),
    )


def strip_history_citations(content: str, cited_indices: list[int]) -> str:
    """去掉历史回答里的引用角标。

    历史 sources 不会带给模型，角标序号在新一轮又从 1 开始；保留旧角标会让模型
    把上一轮的 [1] 当成这一轮的 [1]。只删除本消息实际引用过的序号，避免误删
    代码里的 [1] 之类的普通文本。
    """
    text = content or ""
    numbers: list[str] = []
    for item in cited_indices or []:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if number > 0:
            numbers.append(str(number))
    if numbers:
        return re.sub(rf"\[(?:{'|'.join(numbers)})\]", "", text)
    return _CITATION_ANCHOR_RE.sub("", text)


def _history_pair_messages(turn: Any) -> list[dict[str, str]]:
    if getattr(turn, "status", "") in {"failed", "streaming"}:
        return []
    user_content = str(getattr(turn, "user_content", "") or "").strip()
    assistant_content = str(getattr(turn, "assistant_content", "") or "").strip()
    if not user_content or not assistant_content:
        return []
    cited = list(getattr(turn, "cited_indices", None) or [])
    assistant_content = strip_history_citations(assistant_content, cited)
    if getattr(turn, "status", "") == "stopped":
        assistant_content = f"[上轮回答未完成，内容不完整] {assistant_content}"
    max_chars = max(100, settings.RAG_CHAT_HISTORY_MESSAGE_MAX_CHARS)
    return [
        {"role": "user", "content": user_content[:max_chars]},
        {"role": "assistant", "content": assistant_content[:max_chars]},
    ]


def build_llm_messages(
    query: str,
    sources: list[SourceReference],
    history: Optional[list[Any]] = None,
) -> list[dict[str, str]]:
    """组装 chat/completions 的 messages。

    先保证 system + 本轮资料 + 本轮问题，剩余字符预算从最新历史往旧填；
    历史只放完整的问答对，当前轮资料永远不会被裁掉。
    """
    per_source = _per_source_budget(sources, query)
    current_block = (
        f"参考资料：\n{build_context_block(sources, per_source_chars=per_source)}\n\n"
        f"问题：{query}\n请依据参考资料回答，并按规则标注引用序号。"
    )
    budget = max(
        0,
        settings.RAG_CHAT_PROMPT_MAX_CHARS - len(SYSTEM_PROMPT) - len(current_block),
    )
    selected: list[list[dict[str, str]]] = []
    for turn in reversed((history or [])[-max(1, settings.RAG_CHAT_HISTORY_TURNS) :]):
        pair = _history_pair_messages(turn)
        if not pair:
            continue
        cost = sum(len(item["content"]) for item in pair)
        if cost > budget:
            break
        selected.append(pair)
        budget -= cost
    selected.reverse()
    messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for pair in selected:
        messages.extend(pair)
    messages.append({"role": "user", "content": current_block})
    return messages


def should_rewrite_query(query: str, history: Optional[list[Any]]) -> bool:
    """多轮检索改写开关：只在疑似追问时触发，避免每轮多一次 LLM 调用。"""
    mode = str(settings.RAG_QUERY_REWRITE_MODE or "off").strip().lower()
    if mode == "off" or not history:
        return False
    if mode == "always":
        return True
    if mode != "heuristic":
        return False
    if len(query) <= 30:
        return True
    return bool(
        re.search(r"(它|他|她|其|该|这|那|上述|前面|刚才|继续|还有|呢|吗|么)", query)
    )


def _format_rewrite_history(history: list[Any], query: str) -> str:
    lines: list[str] = []
    max_turns = max(1, settings.RAG_QUERY_REWRITE_MAX_TURNS)
    for turn in history[-max_turns:]:
        user_content = str(getattr(turn, "user_content", "") or "").strip()
        assistant_content = str(getattr(turn, "assistant_content", "") or "").strip()
        if not user_content or not assistant_content:
            continue
        assistant_content = strip_history_citations(
            assistant_content, list(getattr(turn, "cited_indices", None) or [])
        )
        lines.append(f"用户：{user_content[:1000]}")
        lines.append(f"助手：{assistant_content[:1000]}")
    lines.append(f"用户最后一句话：{query}")
    return "\n".join(lines)


def deepseek_thinking_off_body(llm_config: Any) -> Optional[dict[str, Any]]:
    """DeepSeek 关闭思考模式的请求参数。

    只对 DeepSeek 下发；RAG 作答和追问改写都用它，避免先消耗一段思考 token。
    """
    provider = str(getattr(llm_config, "provider", "") or "").lower()
    if provider == "deepseek":
        return {"thinking": {"type": "disabled"}}
    return None


def _rewrite_extra_body(llm_config: Any) -> Optional[dict[str, Any]]:
    """追问改写的关闭思考参数。

    DeepSeek 与阿里云 Qwen3 都关闭思考；其它厂商不认识这些参数，保持原样。
    """
    body = deepseek_thinking_off_body(llm_config)
    if body is not None:
        return body
    provider = str(getattr(llm_config, "provider", "") or "").lower()
    model = str(getattr(llm_config, "model", "") or "").lower()
    if provider == "qwen" and "qwen" in model:
        return {"enable_thinking": False}
    return None


async def rewrite_query(
    llm_config: Any,
    history: list[Any],
    query: str,
) -> str:
    """用历史把追问改写成独立问题；任何失败都返回空串，由调用方回退。"""
    if llm_config is None or not history:
        return ""
    from app.core.workflow_engine.executors.llm import chat_completion

    messages = [
        {"role": "system", "content": _QUERY_REWRITE_SYSTEM_PROMPT},
        {"role": "user", "content": _format_rewrite_history(history, query)},
    ]
    extra_body = _rewrite_extra_body(llm_config)

    async def _call(extra: Optional[dict[str, Any]]) -> str:
        text, _usage, _finish = await chat_completion(
            llm_config,
            messages,
            temperature=0.0,
            max_tokens=max(16, settings.RAG_QUERY_REWRITE_MAX_TOKENS),
            timeout=float(settings.RAG_QUERY_REWRITE_TIMEOUT),
            stream=False,
            extra_body=extra,
        )
        return text or ""

    try:
        text = await _call(extra_body)
    except Exception:  # noqa: BLE001 - 改写失败不能影响 RAG
        if extra_body is None:
            log.warning("RAG 查询改写失败，回退原问题", exc_info=True)
            return ""
        # 个别版本不认关闭思考参数：退一步按原协议再试一次
        try:
            text = await _call(None)
        except Exception:  # noqa: BLE001
            log.warning("RAG 查询改写失败，回退原问题", exc_info=True)
            return ""
    candidate = (text or "").strip()
    if not candidate:
        return ""
    candidate = candidate.splitlines()[0].strip().strip("“”\"'")
    if candidate.startswith("问题："):
        candidate = candidate[3:].strip()
    if not candidate or len(candidate) > 200:
        return ""
    return candidate


def fallback_retrieval_query(history: list[Any], query: str) -> str:
    """改写失败时的兜底检索词：带上最近一轮用户问题，补全指代。

    只拼用户问句、不拼助手回答，避免把上一轮的错误回答带进检索；长度仍受
    query 上限约束。
    """
    if not history:
        return query
    last_user = str(getattr(history[-1], "user_content", "") or "").strip()
    if not last_user or last_user == query:
        return query
    return f"{last_user} {query}"[:2000]


def extract_citation_ids(answer: str, source_count: int) -> list[int]:
    """从回答里抽出实际引用的序号（去重保序），供前端校验角标有效性。"""
    seen: list[int] = []
    for match in _CITATION_ANCHOR_RE.finditer(answer or ""):
        number = int(match.group(1))
        if 1 <= number <= source_count and number not in seen:
            seen.append(number)
    return seen
