"""学校管理端管理审计查询接口。"""
from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, get_db
from app.services import school_audit_service as svc

router = APIRouter(prefix="/audit", tags=["管理审计"])


class AuditActorOut(BaseModel):
    id: int
    name: str


class AuditLogOut(BaseModel):
    id: int
    category: str
    category_label: str
    action: str
    target_type: str = ""
    target_name: str = ""
    related_name: str = ""
    result: str
    actor_id: int
    actor_name: str
    created_at: str


class AuditListOut(BaseModel):
    items: list[AuditLogOut]
    total: int
    page: int
    page_size: int
    actors: list[AuditActorOut] = []


def _reject_cross_tenant(requested: Optional[int], ctx) -> None:
    if requested is not None and int(requested) != int(ctx.tenant_id):
        raise HTTPException(403, "当前账号只能查询本校管理审计记录")


@router.get("/school-logs", response_model=AuditListOut, summary="管理审计列表")
def list_school_logs(
    ctx: OrgAdminDep,
    db: Annotated[Session, Depends(get_db)],
    category: Optional[str] = Query(default=None),
    actor_id: Optional[int] = Query(default=None, ge=1),
    start_date: Optional[str] = Query(default=None, max_length=10),
    end_date: Optional[str] = Query(default=None, max_length=10),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
    tenant_id: Optional[int] = Query(default=None, ge=1),
) -> AuditListOut:
    _reject_cross_tenant(tenant_id, ctx)
    return AuditListOut(
        **svc.list_logs(
            db,
            tenant_id=ctx.tenant_id,
            category=category,
            actor_id=actor_id,
            start_date=start_date,
            end_date=end_date,
            page=page,
            page_size=page_size,
        )
    )
