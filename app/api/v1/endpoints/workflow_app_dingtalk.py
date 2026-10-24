"""工作流应用 · 钉钉 Stream 机器人配置（仅组织管理员）。"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.models.user import User
from app.schemas.workflow_app import (
    WorkflowAppDingTalkMessageOut,
    WorkflowAppDingTalkOut,
    WorkflowAppDingTalkTestOut,
    WorkflowAppDingTalkUpdate,
)
from app.services import dingtalk_channel_service as channel_service
from app.services import workflow_app_service as app_service
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/apps", tags=["工作流应用 · 钉钉"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def _require_admin(ctx: TenantContext, perm: PermissionDep) -> None:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))


@router.get(
    "/{app_id}/dingtalk",
    response_model=WorkflowAppDingTalkOut,
    summary="读取钉钉机器人接入配置",
)
def get_dingtalk_channel(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> WorkflowAppDingTalkOut:
    _require_admin(ctx, perm)
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    channel = channel_service.get_channel(db, ctx.tenant_id, app.id)
    return WorkflowAppDingTalkOut(**channel_service.channel_out(db, channel))


@router.put(
    "/{app_id}/dingtalk",
    response_model=WorkflowAppDingTalkOut,
    summary="保存钉钉机器人接入配置",
)
def upsert_dingtalk_channel(
    app_id: int,
    body: WorkflowAppDingTalkUpdate,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppDingTalkOut:
    _require_admin(ctx, perm)
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    channel = channel_service.upsert_channel(
        db,
        tenant_id=ctx.tenant_id,
        app_id=app.id,
        user_id=user.id,
        client_id=body.client_id,
        client_secret=body.client_secret,
        input_field=body.input_field,
        image_field=body.image_field,
        document_field=body.document_field,
        reply_format=body.reply_format,
        is_enabled=body.is_enabled,
    )
    return WorkflowAppDingTalkOut(**channel_service.channel_out(db, channel))


@router.delete("/{app_id}/dingtalk", summary="解除钉钉机器人接入")
def delete_dingtalk_channel(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> dict:
    _require_admin(ctx, perm)
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    channel_service.delete_channel(db, tenant_id=ctx.tenant_id, app_id=app.id)
    return {"msg": "ok"}


@router.post(
    "/{app_id}/dingtalk/test",
    response_model=WorkflowAppDingTalkTestOut,
    summary="测试钉钉 Client ID / Secret",
)
def test_dingtalk_channel(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> WorkflowAppDingTalkTestOut:
    _require_admin(ctx, perm)
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    result = channel_service.test_channel(db, tenant_id=ctx.tenant_id, app_id=app.id)
    return WorkflowAppDingTalkTestOut(**result)


@router.get(
    "/{app_id}/dingtalk/messages",
    response_model=list[WorkflowAppDingTalkMessageOut],
    summary="钉钉消息接入审计",
)
def list_dingtalk_messages(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[WorkflowAppDingTalkMessageOut]:
    _require_admin(ctx, perm)
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    rows = channel_service.list_messages(
        db, tenant_id=ctx.tenant_id, app_id=app.id, limit=limit
    )
    return [WorkflowAppDingTalkMessageOut.model_validate(row) for row in rows]
