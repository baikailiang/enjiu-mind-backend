"""任务治理管理面：配额策略、用量与审计查询（租户管理员）。"""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, get_db
from app.models.agent_task_governance import TENANT_DEFAULT_USER_ID
from app.services import (
    agent_task_audit_service,
    agent_task_quota_service,
)

router = APIRouter(prefix="/agent-task-admin", tags=["通用任务治理"])


class QuotaPolicyIn(BaseModel):
    user_id: Optional[int] = Field(
        default=None, ge=0, description="空=租户默认策略；>0=指定用户"
    )
    max_concurrent_runs: Optional[int] = Field(default=None, ge=0)
    runs_per_day: Optional[int] = Field(default=None, ge=0)
    tokens_per_day: Optional[int] = Field(default=None, ge=0)
    max_creates_per_minute: Optional[int] = Field(default=None, ge=0)
    enabled: Optional[bool] = None


def _target_user(value: Optional[int]) -> int:
    return TENANT_DEFAULT_USER_ID if value is None else int(value)


@router.get("/quota")
def get_quota_policy(
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    user_id: Optional[int] = Query(default=None, ge=0),
) -> dict[str, Any]:
    target_user = _target_user(user_id)
    policy = agent_task_quota_service.resolve_policy(
        db, tenant_id=ctx.tenant_id, user_id=target_user
    )
    return {
        "tenant_id": ctx.tenant_id,
        "user_id": target_user,
        "policy": asdict(policy),
        "usage": (
            agent_task_quota_service.usage_snapshot(
                db, tenant_id=ctx.tenant_id, user_id=target_user
            )
            if target_user > 0
            else None
        ),
    }


@router.put("/quota")
def put_quota_policy(
    body: QuotaPolicyIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> dict[str, Any]:
    target_user = _target_user(body.user_id)
    before = agent_task_quota_service.resolve_policy(
        db, tenant_id=ctx.tenant_id, user_id=target_user
    )
    row = agent_task_quota_service.upsert_policy(
        db,
        tenant_id=ctx.tenant_id,
        user_id=target_user,
        max_concurrent_runs=body.max_concurrent_runs,
        runs_per_day=body.runs_per_day,
        tokens_per_day=body.tokens_per_day,
        max_creates_per_minute=body.max_creates_per_minute,
        enabled=body.enabled,
    )
    after = agent_task_quota_service.resolve_policy(
        db, tenant_id=ctx.tenant_id, user_id=target_user
    )
    agent_task_audit_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        event_type="quota.update",
        action="update",
        args={"target_user_id": target_user},
        detail={"before": asdict(before), "after": asdict(after)},
    )
    return {
        "tenant_id": row.tenant_id,
        "user_id": row.user_id,
        "max_concurrent_runs": row.max_concurrent_runs,
        "runs_per_day": row.runs_per_day,
        "tokens_per_day": row.tokens_per_day,
        "max_creates_per_minute": row.max_creates_per_minute,
        "enabled": row.enabled,
    }


@router.get("/usage")
def get_usage(
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    user_id: int = Query(..., ge=1),
    usage_date: Optional[date] = Query(default=None),
) -> dict[str, Any]:
    return {
        "tenant_id": ctx.tenant_id,
        "user_id": user_id,
        "usage": agent_task_quota_service.usage_snapshot(
            db,
            tenant_id=ctx.tenant_id,
            user_id=user_id,
            usage_date=usage_date,
        ),
    }


@router.get("/audit")
def list_audit(
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    task_id: Optional[int] = Query(default=None),
    user_id: Optional[int] = Query(default=None),
    event_type: Optional[str] = Query(default=None, max_length=32),
    tool_name: Optional[str] = Query(default=None, max_length=128),
    start: Optional[datetime] = Query(default=None),
    end: Optional[datetime] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    rows, total = agent_task_audit_service.list_audit_logs(
        db,
        tenant_id=ctx.tenant_id,
        task_id=task_id,
        user_id=user_id,
        event_type=event_type,
        tool_name=tool_name,
        start=start,
        end=end,
        limit=limit,
        offset=offset,
    )
    return {
        "items": [agent_task_audit_service.serialize_audit(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }
