"""文档智能体工具网关。

agent-engine 通过 remote_http 工具回调这里。可信来源是引擎携带的
`X-Agent-Run-Context`（用户/租户/知识库/任务），模型参数只允许 query /
section_id / table_id 这类文档内参数，绝不能由模型决定 task_id。
"""
from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.config import settings
from app.models.document_map import MAP_STATUS_READY
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.user import User
from app.services import (
    agent_evidence_service,
    document_map_service,
    import_task_service,
    knowledge_service,
    permission_service,
    rag_chat_service,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-tools", tags=["文档智能体工具"])

_MAX_SECTION_CHARS = 6000
_MAX_TABLE_ROWS = 50
_MAX_SEARCH_TEXT = 2000


@dataclass
class ToolScope:
    db: Session
    ctx: Any
    kb: Any
    task: Any
    map: Any
    run_id: str


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail)


def _decode_context(raw: str) -> dict[str, Any]:
    try:
        data = json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="运行上下文格式不正确") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="运行上下文格式不正确")
    return data


def _scope(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    tool_token: Annotated[Optional[str], Header(alias="X-Agent-Tool-Token")] = None,
    run_id: Annotated[Optional[str], Header(alias="X-Agent-Run-Id")] = None,
    run_context: Annotated[Optional[str], Header(alias="X-Agent-Run-Context")] = None,
) -> ToolScope:
    """校验引擎令牌 + 运行上下文，返回本次工具调用允许访问的文档范围。"""
    if settings.AGENT_TOOL_TOKEN:
        if tool_token != settings.AGENT_TOOL_TOKEN:
            raise _unauthorized("工具令牌无效")
    else:
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "localhost", ""):
            raise _unauthorized("工具令牌未配置，只允许本机调用")

    if not run_context:
        raise HTTPException(status_code=400, detail="缺少运行上下文")
    context = _decode_context(run_context)
    try:
        user_id = int(context["user_id"])
        tenant_id = int(context["tenant_id"])
        kb_id = int(context["kb_id"])
        task_id = str(context["task_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="运行上下文缺少必要字段") from exc

    user = db.get(User, user_id)
    if user is None or not bool(getattr(user, "is_active", True)):
        raise HTTPException(status_code=403, detail="运行用户不可用")
    ctx = permission_service.resolve_permission_context(db, user)
    if ctx.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="运行租户与用户不一致")

    kb = knowledge_service.get_by_id(db, kb_id)
    if kb is None or not ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise HTTPException(status_code=404, detail="知识库不存在")

    task = import_task_service.get_by_task_id(db, task_id)
    if (
        task is None
        or task.kb_id != kb_id
        or (task.tenant_id is not None and task.tenant_id != tenant_id)
    ):
        raise HTTPException(status_code=404, detail="文档不存在")

    map_row = document_map_service.get_map(db, task_id)
    if map_row is None or map_row.status != MAP_STATUS_READY:
        raise HTTPException(status_code=409, detail="文档知识地图尚未生成")
    return ToolScope(
        db=db, ctx=ctx, kb=kb, task=task, map=map_row, run_id=run_id or "unknown"
    )


def _json_list(raw: Optional[str]) -> list[dict[str, Any]]:
    return document_map_service.load_json(raw)


def _section_rows(rows: list[dict[str, Any]], section_id: str) -> Optional[dict[str, Any]]:
    for row in rows:
        if str(row.get("id")) == section_id:
            return row
    return None


def _chunk_source(task: Any, chunk: KnowledgeChunk, *, score: float = 1.0) -> dict[str, Any]:
    media_type = str(chunk.media_type or "document")
    source = rag_chat_service.hit_to_source(
        {
            "id": f"{task.task_id}:{chunk.chunk_index}",
            "task_id": task.task_id,
            "filename": task.filename,
            "media_type": media_type,
            "content_kind": chunk.content_kind,
            "chunk_index": chunk.chunk_index,
            "start_time": (chunk.start_ms or 0) / 1000 if media_type in ("audio", "video") else None,
            "end_time": (chunk.end_ms or 0) / 1000 if media_type in ("audio", "video") else None,
            "speakers": chunk.speakers or "",
            "section": chunk.section or "",
            "text": chunk.content,
            "parent_text": chunk.parent_content or "",
            "score": score,
            "kb_id": task.kb_id,
        }
    )
    return source.to_dict()


def _register_evidence(scope: ToolScope, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return agent_evidence_service.add_evidence(scope.run_id, entries)


@router.post("/doc-brief")
def doc_brief(scope: Annotated[ToolScope, Depends(_scope)]) -> dict[str, Any]:
    """文档简报：主题、结构、核心知识点；概览类问题先读它。"""
    sections = _json_list(scope.map.sections_json)
    tables = _json_list(scope.map.tables_json)
    evidence = _register_evidence(
        scope,
        [
            {
                "chunk_id": f"{scope.task.task_id}:brief",
                "doc_id": scope.task.task_id,
                "doc_name": scope.task.filename,
                "doc_type": rag_chat_service.doc_type_of("document", scope.task.filename),
                "score": 1.0,
                "snippet": (scope.map.brief or "")[:500],
                "section": "文档简报",
                "chunk_index": None,
                "content_kind": "text",
                "kb_id": scope.task.kb_id,
                "snippet_truncated": len(scope.map.brief or "") > 500,
                "total_chars": len(scope.map.brief or ""),
                "table_rows": None,
            }
        ],
    )
    return {
        "brief": scope.map.brief,
        "section_count": len(sections),
        "table_count": len(tables),
        "evidence_id": evidence[0]["evidence_id"] if evidence else None,
    }


@router.post("/doc-outline")
def doc_outline(scope: Annotated[ToolScope, Depends(_scope)]) -> dict[str, Any]:
    """目录 + 章节摘要 + 表格清单；决定接着读哪一节/哪张表。"""
    sections = _json_list(scope.map.sections_json)
    tables = _json_list(scope.map.tables_json)
    return {
        "sections": [
            {
                "id": item.get("id"),
                "title": item.get("title"),
                "level": item.get("level"),
                "summary": item.get("summary"),
                "chunk_count": item.get("chunk_count"),
                "table_ids": item.get("table_ids") or [],
            }
            for item in sections
        ],
        "tables": [
            {
                "id": item.get("id"),
                "section_id": item.get("section_id"),
                "caption": item.get("caption"),
                "row_count": item.get("row_count"),
                "column_count": item.get("column_count"),
                "summary": item.get("summary"),
            }
            for item in tables
        ],
    }


class SectionBody(BaseModel):
    section_id: str = Field(min_length=1, max_length=32)


@router.post("/doc-section")
def doc_section(
    body: SectionBody, scope: Annotated[ToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """读取某一节的正文（按 chunk_index 聚合，限制在 6000 字内）。"""
    sections = _json_list(scope.map.sections_json)
    section = _section_rows(sections, body.section_id)
    if section is None:
        raise HTTPException(status_code=404, detail="章节不存在")

    indexes = [int(i) for i in (section.get("chunk_indexes") or []) if isinstance(i, (int, str))]
    chunks = list(
        scope.db.scalars(
            select(KnowledgeChunk)
            .where(
                KnowledgeChunk.task_id == scope.task.task_id,
                KnowledgeChunk.chunk_index.in_(indexes),
                KnowledgeChunk.enabled.is_(True),
            )
            .order_by(KnowledgeChunk.chunk_index.asc())
        ).all()
    )
    if not chunks:
        raise HTTPException(status_code=404, detail="章节正文不存在")

    parts: list[str] = []
    used = 0
    for chunk in chunks:
        text = chunk.content or ""
        if chunk.media_type in ("audio", "video") and chunk.start_ms:
            text = f"[{rag_chat_service.format_timecode(chunk.start_ms / 1000)}] {text}"
        if used + len(text) > _MAX_SECTION_CHARS:
            text = text[: max(0, _MAX_SECTION_CHARS - used)]
        if text:
            parts.append(text)
            used += len(text)
        if used >= _MAX_SECTION_CHARS:
            break

    source = _chunk_source(scope.task, chunks[0])
    source["snippet"] = section.get("summary") or source.get("snippet") or ""
    source["snippet_truncated"] = True
    evidence = _register_evidence(scope, [source])
    return {
        "section": {
            "id": section.get("id"),
            "title": section.get("title"),
            "summary": section.get("summary"),
        },
        "content": "\n\n".join(parts),
        "truncated": used >= _MAX_SECTION_CHARS,
        "evidence_id": evidence[0]["evidence_id"] if evidence else None,
    }


class TableBody(BaseModel):
    table_id: str = Field(min_length=1, max_length=32)
    row_start: int = Field(default=0, ge=0)
    row_limit: int = Field(default=20, ge=1, le=_MAX_TABLE_ROWS)


@router.post("/doc-table")
def doc_table(
    body: TableBody, scope: Annotated[ToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """读取某张表的表头 + 指定行；避免模型一次吞整张长表。"""
    tables = _json_list(scope.map.tables_json)
    table = next((row for row in tables if str(row.get("id")) == body.table_id), None)
    if table is None:
        raise HTTPException(status_code=404, detail="表格不存在")
    chunk_index = table.get("chunk_index")
    chunk = scope.db.scalar(
        select(KnowledgeChunk).where(
            KnowledgeChunk.task_id == scope.task.task_id,
            KnowledgeChunk.chunk_index == chunk_index,
            KnowledgeChunk.enabled.is_(True),
        )
    )
    if chunk is None:
        raise HTTPException(status_code=404, detail="表格正文不存在")

    lines = chunk.content.splitlines()
    start = next(
        (
            i
            for i in range(len(lines) - 1)
            if lines[i].lstrip().startswith("|")
            and rag_chat_service._TABLE_SEPARATOR_RE.match(lines[i + 1])
        ),
        None,
    )
    if start is None:
        raise HTTPException(status_code=409, detail="该切片不是可解析的表格")
    header, separator = lines[start], lines[start + 1]
    rows = [line for line in lines[start + 2 :] if line.lstrip().startswith("|")]
    selected = rows[body.row_start : body.row_start + body.row_limit]
    table_text = "\n".join([header, separator, *selected])

    source = _chunk_source(scope.task, chunk)
    source["snippet"] = rag_chat_service.build_source_preview(chunk.content)[0]
    evidence = _register_evidence(scope, [source])
    return {
        "table_id": table.get("id"),
        "caption": table.get("caption"),
        "header": header,
        "rows": selected,
        "row_start": body.row_start,
        "row_limit": body.row_limit,
        "total_rows": len(rows),
        "truncated": body.row_start + len(selected) < len(rows),
        "content": table_text,
        "evidence_id": evidence[0]["evidence_id"] if evidence else None,
    }


class SearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=10)


@router.post("/doc-search")
def doc_search(
    body: SearchBody, scope: Annotated[ToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """在当前文档内做混合检索；返回命中的证据与正文片段。"""
    try:
        embedding_config = rag_chat_service.resolve_kb_embedding(
            scope.db, scope.task.kb_id, tenant_id=scope.ctx.tenant_id
        )
        hits = rag_chat_service.retrieve_hits(
            body.query,
            kb_id=scope.task.kb_id,
            task_ids=[scope.task.task_id],
            top_k=body.top_k,
            embedding_config=embedding_config,
            permission=scope.ctx.milvus_prefilter(),
        )
    except Exception as exc:  # noqa: BLE001 - 工具失败以结构化错误回给模型
        log.warning("文档智能体检索失败：task_id=%s", scope.task.task_id, exc_info=True)
        return {"hits": [], "error": f"检索失败：{type(exc).__name__}: {exc}"}

    entries: list[dict[str, Any]] = []
    for hit in hits:
        source = rag_chat_service.hit_to_source(hit)
        payload = source.to_dict()
        entries.append(payload)
    registered = _register_evidence(scope, entries)
    return {
        "hits": [
            {
                "evidence_id": item.get("evidence_id"),
                "section": item.get("section"),
                "score": item.get("score"),
                "text": (item.get("snippet") or "")[:_MAX_SEARCH_TEXT],
                "chunk_index": item.get("chunk_index"),
            }
            for item in registered
        ],
        "count": len(registered),
    }
