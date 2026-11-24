"""安全中心 P0 接口：只读聚合与待审批列表。"""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, PermissionDep
from app.core.config import settings
from app.db.session import SessionLocal, get_db
from app.models.capture import UserCaptureSettings
from app.services import security_center_service as svc
from app.services import security_policy_service as policy_svc

router = APIRouter(prefix="/security", tags=["security"])
DbDep = Annotated[Session, Depends(get_db)]


class PolicyUpdate(BaseModel):
    settings: dict[str, Any]


class PolicyPreviewBody(BaseModel):
    scope: str = "tenant"
    target_id: str = ""
    settings: dict[str, Any]


class MemoryPrivacyBody(BaseModel):
    recall: bool
    capture: bool


def _policy_http(exc: policy_svc.PolicyError) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": exc.code, "message": exc.message},
    )


@router.get("/overview", summary="安全总览（管理员）")
async def overview(ctx: OrgAdminDep, db: DbDep) -> dict[str, Any]:
    return await svc.overview(db, ctx)


@router.get("/engines", summary="引擎与沙箱健康（管理员）")
async def engines(ctx: OrgAdminDep, db: DbDep) -> dict[str, Any]:
    return {"engines": await svc.collect_engines(db, ctx.tenant_id)}


@router.get("/agents", summary="智能体风险清单（管理员）")
def agents(ctx: OrgAdminDep, db: DbDep) -> dict[str, Any]:
    return {"agents": svc.list_agent_risks(db, ctx.tenant_id)}


@router.get("/approvals", summary="待审批与确认（当前用户）")
def approvals(
    ctx: PermissionDep,
    db: DbDep,
    limit: int = Query(default=50, ge=1, le=100),
) -> dict[str, Any]:
    return {"items": svc.list_approvals(db, ctx, limit=limit)}


def _approval_snapshot(ctx, limit: int = 20) -> dict[str, Any]:
    with SessionLocal() as db:
        items = svc.list_approvals(db, ctx, limit=limit)
        count = svc.count_approvals(db, ctx)
    return {
        "count": count,
        "items": [
            {
                "id": item["task_id"],
                "title": item["title"] or item["summary"],
                "kind": item["kind"],
                "risk": item["risk"],
                "can_respond": item["can_respond"],
            }
            for item in items
        ],
    }


@router.get("/approvals/events", summary="审批变更推送（SSE）")
async def approval_events(request: Request, ctx: PermissionDep):
    async def stream():
        last = ""
        while True:
            if await request.is_disconnected():
                return
            try:
                payload = await asyncio.to_thread(_approval_snapshot, ctx)
            except Exception:  # noqa: BLE001 - 单次查询失败不终止推送
                payload = {"count": 0, "items": []}
            encoded = json.dumps(payload, ensure_ascii=False)
            if encoded != last:
                last = encoded
                yield f"event: approvals\ndata: {encoded}\n\n"
            await asyncio.sleep(2.0)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/policy", summary="租户安全策略与平台基线")
def get_policy(ctx: OrgAdminDep, db: DbDep) -> dict[str, Any]:
    return policy_svc.serialize(db, ctx.tenant_id)


@router.put("/policy", summary="保存租户安全策略（只能收紧）")
def put_policy(body: PolicyUpdate, ctx: OrgAdminDep, db: DbDep) -> dict[str, Any]:
    try:
        row = policy_svc.save_policy(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            scope="tenant",
            target_id="",
            payload=body.settings,
        )
    except policy_svc.PolicyError as exc:
        raise _policy_http(exc)
    return {"version": row.version, **policy_svc.serialize(db, ctx.tenant_id)}


@router.get("/agent-policy/{slug}", summary="智能体安全覆盖与有效策略")
def get_agent_policy(slug: str, ctx: OrgAdminDep, db: DbDep) -> dict[str, Any]:
    return policy_svc.serialize(db, ctx.tenant_id, agent_slug=slug)


@router.put("/agent-policy/{slug}", summary="保存智能体安全覆盖（只能收紧）")
def put_agent_policy(
    slug: str, body: PolicyUpdate, ctx: OrgAdminDep, db: DbDep
) -> dict[str, Any]:
    try:
        row = policy_svc.save_policy(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            scope="agent",
            target_id=slug,
            payload=body.settings,
        )
    except policy_svc.PolicyError as exc:
        raise _policy_http(exc)
    return {
        "version": row.version,
        **policy_svc.serialize(db, ctx.tenant_id, agent_slug=slug),
    }


@router.get("/me", summary="个人记忆隐私设置")
def get_memory_privacy(ctx: PermissionDep, db: DbDep) -> dict[str, Any]:
    row = db.scalar(
        select(UserCaptureSettings).where(UserCaptureSettings.user_id == ctx.user_id)
    )
    return {
        "recall": bool(row.memory_recall_enabled) if row else True,
        "capture": bool(row.memory_capture_enabled) if row else True,
    }


@router.put("/me", summary="保存个人记忆隐私设置")
def put_memory_privacy(
    body: MemoryPrivacyBody, ctx: PermissionDep, db: DbDep
) -> dict[str, Any]:
    row = db.scalar(
        select(UserCaptureSettings).where(UserCaptureSettings.user_id == ctx.user_id)
    )
    if row is None:
        row = UserCaptureSettings(user_id=ctx.user_id, tenant_id=ctx.tenant_id)
        db.add(row)
    row.memory_recall_enabled = bool(body.recall)
    row.memory_capture_enabled = bool(body.capture)
    db.commit()
    return {"recall": bool(body.recall), "capture": bool(body.capture)}


@router.get("/engine-agents", summary="内置智能体（可按 Agent 配置策略）")
def engine_agents(ctx: OrgAdminDep) -> dict[str, Any]:
    seen: set[str] = set()
    items = []
    for agent_id, label in (
        (settings.AGENT_TASK_AGENT_ID, "通用任务"),
        (settings.AGENT_ENGINE_AGENT_ID, "文档问答"),
    ):
        value = str(agent_id or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        items.append({"agent_id": value, "label": label})
    return {"agents": items}


@router.get("/engine-agent-policy/{agent_id}", summary="内置智能体策略")
def get_engine_agent_policy(
    agent_id: str, ctx: OrgAdminDep, db: DbDep
) -> dict[str, Any]:
    return policy_svc.serialize(db, ctx.tenant_id, engine_agent_id=agent_id)


@router.put("/engine-agent-policy/{agent_id}", summary="保存内置智能体策略（只能收紧）")
def put_engine_agent_policy(
    agent_id: str, body: PolicyUpdate, ctx: OrgAdminDep, db: DbDep
) -> dict[str, Any]:
    try:
        row = policy_svc.save_policy(
            db,
            tenant_id=ctx.tenant_id,
            actor_id=ctx.user_id,
            scope="engine_agent",
            target_id=agent_id,
            payload=body.settings,
        )
    except policy_svc.PolicyError as exc:
        raise _policy_http(exc)
    return {
        "version": row.version,
        **policy_svc.serialize(db, ctx.tenant_id, engine_agent_id=agent_id),
    }


@router.post("/policy/preview", summary="策略预演（不保存）")
def preview_policy(
    body: PolicyPreviewBody, ctx: OrgAdminDep, db: DbDep
) -> dict[str, Any]:
    try:
        return policy_svc.preview_policy(
            db, ctx.tenant_id, body.scope, body.target_id, body.settings
        )
    except policy_svc.PolicyError as exc:
        raise _policy_http(exc)


@router.get("/policy-audit", summary="策略变更审计")
def policy_audit(
    ctx: OrgAdminDep,
    db: DbDep,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    rows, total = policy_svc.list_audits(db, ctx.tenant_id, limit=limit, offset=offset)
    return {
        "items": [
            {
                "id": row.id,
                "scope": row.scope,
                "target_id": row.target_id,
                "actor_id": row.actor_id,
                "version": row.version,
                "changes": json.loads(row.diff_json or "[]"),
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }