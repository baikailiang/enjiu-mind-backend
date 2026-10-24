"""应用统一接入渠道管理（仅组织管理员）。"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.schemas.workflow_app import WorkflowAppChannelOut
from app.services import workflow_app_service as app_service
from app.services import workflow_channel_service
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/apps", tags=["工作流应用 · 接入渠道"])

DbDep = Annotated[Session, Depends(get_db)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


@router.get(
    "/{app_id}/channels",
    response_model=list[WorkflowAppChannelOut],
    summary="应用接入渠道总览",
)
def list_channels(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> list[WorkflowAppChannelOut]:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    rows = workflow_channel_service.list_channels(
        db, tenant_id=ctx.tenant_id, app_id=app_id
    )
    return [WorkflowAppChannelOut(**row) for row in rows]
