"""平台级长期记忆管理：当前用户跨工作流、任务、文档和会话的 Memory Hub。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.models.user import User
from app.services import platform_memory_service as memory_service
from app.services import workflow_memory_service as memory_format
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/memory", tags=["长期记忆"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


class MemoryUpdate(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


def _target():
    try:
        return memory_service.engine_target()
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _memory_out(row: dict[str, Any]) -> dict[str, Any]:
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    category = str(metadata.get("type") or "other")
    raw_confidence = metadata.get("confidence")
    try:
        confidence = float(raw_confidence) if raw_confidence is not None else None
    except (TypeError, ValueError):
        confidence = None
    raw_revision = metadata.get("revision")
    try:
        revision = int(raw_revision) if raw_revision is not None else 1
    except (TypeError, ValueError):
        revision = 1
    return {
        "id": str(row.get("id") or ""),
        "content": str(row.get("memory") or ""),
        "type": category,
        "type_label": memory_format.CATEGORY_LABELS.get(
            category, memory_format.CATEGORY_LABELS["other"]
        ),
        "scope": str(metadata.get("scope") or ""),
        "task_id": str(metadata.get("task_id") or ""),
        "source_type": str(metadata.get("source_type") or ""),
        "source_id": str(metadata.get("source_id") or ""),
        "entity": str(metadata.get("entity") or ""),
        "confidence": confidence,
        "uncertain": memory_format.is_uncertain(row),
        "status": str(metadata.get("status") or "active"),
        "conflict": metadata.get("conflict") is True,
        "revision": revision,
        "source": str(metadata.get("source") or ""),
        "created_at": str(row.get("created_at") or "") or None,
    }


@router.get(
    "/memories",
    summary="列出当前用户的平台记忆",
)
async def list_memories(
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
    source_type: str = Query(default=""),
    scope: str = Query(default=""),
    type_: str = Query(default="", alias="type"),
    keyword: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    target = _target()
    try:
        rows = await memory_service.list_memories(
            target,
            ctx.tenant_id,
            user.id,
            source_type=source_type,
            scope=scope,
            type_=type_,
            keyword=keyword,
            limit=limit,
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"items": [_memory_out(row) for row in rows], "total": len(rows)}


@router.patch("/memories/{memory_id}", summary="修改一条平台记忆")
async def update_memory(
    memory_id: str,
    body: MemoryUpdate,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> dict[str, Any]:
    target = _target()
    try:
        updated = await memory_service.update_memory(
            target, ctx.tenant_id, user.id, memory_id, body.content.strip()
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="记忆不存在或不可修改")
    return {"id": memory_id, "updated": True}


@router.delete("/memories/{memory_id}", summary="删除一条平台记忆")
async def delete_memory(
    memory_id: str,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> dict[str, Any]:
    target = _target()
    try:
        deleted = await memory_service.delete_memory(
            target, ctx.tenant_id, user.id, memory_id
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="记忆不存在或不可删除")
    return {"id": memory_id, "deleted": True}


@router.post("/memories/{memory_id}/resolve", summary="采用冲突记忆中的这一条")
async def resolve_memory(
    memory_id: str,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
) -> dict[str, Any]:
    target = _target()
    try:
        resolved = await memory_service.resolve_memory(
            target, ctx.tenant_id, user.id, memory_id
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not resolved:
        raise HTTPException(status_code=404, detail="记忆不存在或不可处理")
    return {"id": memory_id, "resolved": True}
