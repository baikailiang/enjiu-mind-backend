"""通用任务智能体工具网关。

agent-engine 的任务引擎加载本地 `kb_search` 工具，执行时回调这里。可信范围只来自
引擎携带的 `X-Agent-Run-Context`（用户/租户/任务），模型只能传 query / top_k /
kb_id 这类检索参数，不能自己决定访问哪个用户或任务。

检索走与普通 RAG 同一套权限：SQL 用 `kb_read_conditions` 校验知识库可见性，
Milvus 用 `milvus_prefilter` 做向量前置过滤，不额外放开任何跨租户数据。
"""
from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.config import settings
from app.models.agent_task import AgentTask
from app.models.document_map import MAP_STATUS_READY
from app.models.import_task import KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.mcp import McpServer, RegisteredTool
from app.models.user import User
from app.services import (
    document_map_service,
    import_task_service,
    knowledge_service,
    mcp_client,
    permission_service,
    rag_chat_service,
    web_search_service,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-task-tools", tags=["任务智能体工具"])

_MAX_SEARCH_TEXT = 2000


@dataclass
class TaskToolScope:
    db: Session
    ctx: permission_service.PermissionContext
    task: AgentTask
    run_id: str
    security: dict[str, Any]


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
) -> TaskToolScope:
    """校验任务引擎令牌 + 运行上下文，返回本次调用允许访问的任务范围。"""
    if settings.AGENT_TASK_TOOL_TOKEN:
        if tool_token != settings.AGENT_TASK_TOOL_TOKEN:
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
        task_id = int(context["task_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="运行上下文缺少必要字段") from exc

    user = db.get(User, user_id)
    if user is None or not bool(getattr(user, "is_active", True)):
        raise HTTPException(status_code=403, detail="运行用户不可用")
    ctx = permission_service.resolve_permission_context(db, user)
    if ctx.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="运行租户与用户不一致")

    task = db.get(AgentTask, task_id)
    if (
        task is None
        or task.tenant_id != tenant_id
        or task.user_id != user_id
        or task.collab_thread_id is not None
    ):
        raise HTTPException(status_code=404, detail="任务不存在")
    return TaskToolScope(db=db, ctx=ctx, task=task, run_id=run_id or "unknown",
                         security=context.get("security") or {})


class KbSearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=10)
    kb_id: Optional[int] = Field(default=None, ge=1)


@router.post("/kb-search")
def kb_search(
    body: KbSearchBody, scope: Annotated[TaskToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """在当前用户可见的知识库里做混合检索，返回片段与来源信息。"""
    visible_ids = set(permission_service.visible_kb_ids(scope.db, scope.ctx))
    if body.kb_id is not None and body.kb_id not in visible_ids:
        raise HTTPException(status_code=404, detail="知识库不存在")
    if not visible_ids:
        return {"hits": [], "count": 0, "kb_id": body.kb_id, "message": "没有可检索的知识库"}

    kb = knowledge_service.get_by_id(scope.db, body.kb_id) if body.kb_id else None
    if body.kb_id is not None and kb is None:
        raise HTTPException(status_code=404, detail="知识库不存在")

    try:
        embedding_config = rag_chat_service.resolve_kb_embedding(
            scope.db, body.kb_id, tenant_id=scope.ctx.tenant_id
        )
        hits = rag_chat_service.retrieve_hits(
            body.query,
            kb_id=body.kb_id,
            top_k=body.top_k,
            embedding_config=embedding_config,
            permission=scope.ctx.milvus_prefilter(),
        )
    except Exception as exc:  # noqa: BLE001 - 工具失败以结构化错误回给模型
        log.warning("任务智能体检索失败：task_id=%s", scope.task.id, exc_info=True)
        return {"hits": [], "count": 0, "error": f"检索失败：{type(exc).__name__}: {exc}"}

    items: list[dict[str, Any]] = []
    for hit in hits:
        source = rag_chat_service.hit_to_source(hit)
        text = source.full_content or source.snippet
        items.append(
            {
                "doc_id": source.doc_id,
                "doc_name": source.doc_name,
                "doc_type": source.doc_type,
                "section": source.section,
                "score": source.score,
                "chunk_index": source.chunk_index,
                "kb_id": source.kb_id,
                "time": source.formatted_time,
                "text": text[:_MAX_SEARCH_TEXT],
                "truncated": len(text) > _MAX_SEARCH_TEXT,
            }
        )
    return {
        "hits": items,
        "count": len(items),
        "kb_id": body.kb_id,
        "kb_name": kb.name if kb is not None else None,
    }


def _task_document(scope: TaskToolScope, doc_id: str) -> KnowledgeImportTask:
    """按 kb_search 返回的 doc_id 取文档，并叠加知识库与文档级可见性。"""
    document = import_task_service.get_by_task_id(scope.db, doc_id)
    if document is None:
        raise HTTPException(status_code=404, detail="文档不存在")
    kb = knowledge_service.get_by_id(scope.db, document.kb_id)
    if kb is None or not scope.ctx.can_read_row(
        tenant_id=kb.tenant_id,
        visibility=kb.visibility,
        scope_id=kb.scope_id,
        owner_id=kb.owner_id,
    ):
        raise HTTPException(status_code=404, detail="文档不存在")
    if not scope.ctx.can_read_row(
        tenant_id=document.tenant_id,
        visibility=document.visibility,
        scope_id=document.scope_id,
        owner_id=document.owner_id,
    ):
        raise HTTPException(status_code=404, detail="文档不存在")
    return document


class KbDocOutlineBody(BaseModel):
    doc_id: str = Field(min_length=1, max_length=64)


@router.post("/kb-doc-outline")
def kb_doc_outline(
    body: KbDocOutlineBody, scope: Annotated[TaskToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """读取知识库文档的简报、章节和表格清单。"""
    document = _task_document(scope, body.doc_id)
    map_row = document_map_service.get_map(scope.db, document.task_id)
    sections = document_map_service.load_json(map_row.sections_json) if map_row else []
    tables = document_map_service.load_json(map_row.tables_json) if map_row else []
    if map_row is not None and map_row.status == MAP_STATUS_READY:
        brief = map_row.brief or (document.summary or "")
    else:
        # 地图未就绪时仍给出基本信息；正文工具会返回明确状态。
        brief = (document.summary or "").strip()[:1600]
    return {
        "ok": True,
        "doc_id": document.task_id,
        "doc_name": document.filename,
        "kb_id": document.kb_id,
        "map_status": map_row.status if map_row is not None else "missing",
        "brief": brief,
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


class KbDocReadBody(BaseModel):
    doc_id: str = Field(min_length=1, max_length=64)
    target: str = Field(default="brief", pattern="^(brief|section|table|search)$")
    section_id: Optional[str] = Field(default=None, max_length=32)
    table_id: Optional[str] = Field(default=None, max_length=32)
    query: Optional[str] = Field(default=None, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=10)
    row_start: int = Field(default=0, ge=0)
    row_limit: int = Field(default=20, ge=1, le=50)


@router.post("/kb-doc-read")
def kb_doc_read(
    body: KbDocReadBody, scope: Annotated[TaskToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """按文档 ID 读取简报、章节、表格或在当前文档内检索。"""
    document = _task_document(scope, body.doc_id)
    map_row = document_map_service.get_map(scope.db, document.task_id)
    sections = document_map_service.load_json(map_row.sections_json) if map_row else []
    tables = document_map_service.load_json(map_row.tables_json) if map_row else []

    if body.target == "brief":
        brief = (
            map_row.brief
            if map_row is not None and map_row.status == MAP_STATUS_READY
            else (document.summary or "")
        )
        return {
            "ok": True,
            "doc_id": document.task_id,
            "doc_name": document.filename,
            "brief": brief,
            "section_count": len(sections),
            "table_count": len(tables),
        }

    if body.target in ("section", "table") and (
        map_row is None or map_row.status != MAP_STATUS_READY
    ):
        return {
            "ok": False,
            "doc_id": document.task_id,
            "error": "文档知识地图尚未就绪，请先使用 target=brief 或 target=search",
        }

    if body.target == "section":
        section_id = str(body.section_id or "").strip()
        section = next(
            (item for item in sections if str(item.get("id")) == section_id), None
        )
        if section is None:
            raise HTTPException(status_code=404, detail="章节不存在")
        indexes = [
            int(index)
            for index in (section.get("chunk_indexes") or [])
            if isinstance(index, (int, str))
        ]
        chunks = list(
            scope.db.scalars(
                select(KnowledgeChunk)
                .where(
                    KnowledgeChunk.task_id == document.task_id,
                    KnowledgeChunk.chunk_index.in_(indexes),
                    KnowledgeChunk.enabled.is_(True),
                )
                .order_by(KnowledgeChunk.chunk_index.asc())
            ).all()
        )
        parts: list[str] = []
        used = 0
        for chunk in chunks:
            text = chunk.content or ""
            if used + len(text) > 6000:
                text = text[: max(0, 6000 - used)]
            if text:
                parts.append(text)
                used += len(text)
            if used >= 6000:
                break
        return {
            "ok": True,
            "doc_id": document.task_id,
            "doc_name": document.filename,
            "section": {
                "id": section.get("id"),
                "title": section.get("title"),
                "summary": section.get("summary"),
            },
            "content": "\n\n".join(parts),
            "truncated": used >= 6000,
        }

    if body.target == "table":
        table_id = str(body.table_id or "").strip()
        table = next(
            (item for item in tables if str(item.get("id")) == table_id), None
        )
        if table is None:
            raise HTTPException(status_code=404, detail="表格不存在")
        chunk = scope.db.scalar(
            select(KnowledgeChunk).where(
                KnowledgeChunk.task_id == document.task_id,
                KnowledgeChunk.chunk_index == table.get("chunk_index"),
                KnowledgeChunk.enabled.is_(True),
            )
        )
        if chunk is None:
            raise HTTPException(status_code=404, detail="表格正文不存在")
        lines = (chunk.content or "").splitlines()
        start = next(
            (
                index
                for index in range(len(lines) - 1)
                if lines[index].lstrip().startswith("|")
                and rag_chat_service._TABLE_SEPARATOR_RE.match(lines[index + 1])
            ),
            None,
        )
        if start is None:
            return {"ok": False, "doc_id": document.task_id, "error": "表格无法解析"}
        header, separator = lines[start], lines[start + 1]
        rows = [
            line for line in lines[start + 2 :] if line.lstrip().startswith("|")
        ]
        selected = rows[body.row_start : body.row_start + body.row_limit]
        return {
            "ok": True,
            "doc_id": document.task_id,
            "doc_name": document.filename,
            "table_id": table.get("id"),
            "caption": table.get("caption"),
            "header": header,
            "rows": selected,
            "row_start": body.row_start,
            "row_limit": body.row_limit,
            "total_rows": len(rows),
            "truncated": body.row_start + len(selected) < len(rows),
            "content": "\n".join([header, separator, *selected]),
        }

    query = str(body.query or "").strip()
    if not query:
        raise HTTPException(status_code=422, detail="检索需要 query")
    try:
        embedding_config = rag_chat_service.resolve_kb_embedding(
            scope.db,
            document.kb_id,
            tenant_id=scope.ctx.tenant_id,
        )
        hits = rag_chat_service.retrieve_hits(
            query,
            kb_id=document.kb_id,
            task_ids=[document.task_id],
            top_k=body.top_k,
            embedding_config=embedding_config,
            permission=scope.ctx.milvus_prefilter(),
        )
    except Exception as exc:  # noqa: BLE001 - 工具失败以结构化错误回给模型
        log.warning("任务文档检索失败：doc_id=%s", document.task_id, exc_info=True)
        return {
            "ok": False,
            "doc_id": document.task_id,
            "error": f"检索失败：{type(exc).__name__}: {exc}",
        }
    items = []
    for hit in hits:
        source = rag_chat_service.hit_to_source(hit)
        text = source.full_content or source.snippet
        items.append(
            {
                "doc_id": source.doc_id,
                "doc_name": source.doc_name,
                "section": source.section,
                "score": source.score,
                "chunk_index": source.chunk_index,
                "text": text[:_MAX_SEARCH_TEXT],
                "truncated": len(text) > _MAX_SEARCH_TEXT,
            }
        )
    return {
        "ok": True,
        "doc_id": document.task_id,
        "doc_name": document.filename,
        "query": query,
        "hits": items,
        "count": len(items),
    }


class WebSearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=10)


@router.post("/web-search")
async def web_search(
    body: WebSearchBody, scope: Annotated[TaskToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """任务智能体的公开网页搜索；Key 与厂商调用都留在后端。"""
    return await web_search_service.search_web(body.query, top_k=body.top_k)


class WebFetchBody(BaseModel):
    url: str = Field(min_length=1, max_length=2000)
    max_chars: int = Field(default=4000, ge=200, le=20000)


@router.post("/web-fetch")
async def web_fetch(
    body: WebFetchBody, scope: Annotated[TaskToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """读取公开网页正文；拒绝内网/回环/保留地址与非文本响应。"""
    try:
        return await web_search_service.fetch_web_page(
            body.url, max_chars=body.max_chars
        )
    except web_search_service.WebFetchError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - 工具失败以结构化错误回给模型
        log.warning("网页读取失败：%s", body.url, exc_info=True)
        return {"ok": False, "error": f"读取失败：{type(exc).__name__}: {exc}"}


def _mcp_server_allowed(scope: TaskToolScope, server_name: str) -> bool:
    policy = scope.security or {}
    mcp = policy.get("mcp_servers") or {}
    allow = {str(item) for item in (mcp.get("allow") or []) if item}
    deny = {str(item) for item in (mcp.get("deny") or []) if item}
    if server_name in deny:
        return False
    return not allow or server_name in allow


@router.post("/mcp-list")
def mcp_list(scope: Annotated[TaskToolScope, Depends(_scope)]) -> dict[str, Any]:
    """列出本租户启用中的 MCP 服务器与已同步工具（不含地址与鉴权头）。"""
    servers = [
        server for server in scope.db.scalars(
            select(McpServer).where(
                McpServer.tenant_id == scope.ctx.tenant_id,
                McpServer.is_enabled.is_(True),
            )
        ).all()
        if _mcp_server_allowed(scope, server.name)
    ]
    if not servers:
        return {"servers": [], "tools": [], "count": 0}
    by_id = {server.id: server for server in servers}
    tools = list(
        scope.db.scalars(
            select(RegisteredTool).where(
                RegisteredTool.mcp_server_id.in_(list(by_id)),
                RegisteredTool.is_active.is_(True),
                or_(
                    RegisteredTool.tenant_id == scope.ctx.tenant_id,
                    RegisteredTool.tenant_id.is_(None),
                ),
            ).order_by(RegisteredTool.name.asc())
        ).all()
    )
    items = []
    for tool in tools:
        server = by_id.get(tool.mcp_server_id or 0)
        if server is None:
            continue
        try:
            schema = json.loads(tool.input_schema or "{}")
        except (TypeError, ValueError):
            schema = {}
        items.append(
            {
                "name": tool.name,
                "server": server.name,
                "original_name": tool.original_name or tool.name,
                "description": (tool.description or "")[:500],
                "input_schema": schema if isinstance(schema, dict) else {},
            }
        )
    return {
        "servers": [{"name": server.name, "transport": server.transport} for server in servers],
        "tools": items,
        "count": len(items),
    }


class McpCallBody(BaseModel):
    tool: str = Field(min_length=1, max_length=160)
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post("/mcp-call")
async def mcp_call(
    body: McpCallBody, scope: Annotated[TaskToolScope, Depends(_scope)]
) -> dict[str, Any]:
    """按注册表工具名调用 MCP 工具；租户、启用状态与工具归属都在后端校验。"""
    tool = scope.db.scalar(
        select(RegisteredTool).where(
            RegisteredTool.name == body.tool,
            RegisteredTool.is_active.is_(True),
            or_(
                RegisteredTool.tenant_id == scope.ctx.tenant_id,
                RegisteredTool.tenant_id.is_(None),
            ),
        )
    )
    if tool is None or tool.mcp_server_id is None:
        raise HTTPException(status_code=404, detail="MCP 工具不存在或已失效")
    server = scope.db.get(McpServer, tool.mcp_server_id)
    if (
        server is None
        or server.tenant_id != scope.ctx.tenant_id
        or not server.is_enabled
        or not _mcp_server_allowed(scope, server.name)
    ):
        raise HTTPException(status_code=404, detail="MCP 服务器不存在或已停用")

    try:
        result = await mcp_client.call_tool(
            server,
            tool.original_name or tool.name,
            body.arguments,
            timeout=max(5.0, float(settings.AGENT_MCP_CALL_TIMEOUT_SECONDS or 60)),
        )
    except mcp_client.McpClientError as exc:
        return {
            "ok": False,
            "tool": tool.name,
            "code": getattr(exc, "code", ""),
            "error": str(exc),
        }
    except Exception as exc:  # noqa: BLE001 - 工具失败以结构化错误回给模型
        log.warning("MCP 工具调用失败：%s", tool.name, exc_info=True)
        return {
            "ok": False,
            "tool": tool.name,
            "error": f"调用失败：{type(exc).__name__}: {exc}",
        }
    return {"ok": True, "tool": tool.name, "result": result}
