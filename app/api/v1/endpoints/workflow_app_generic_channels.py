"""工作流应用 · 通用渠道配置（仅组织管理员）。

只负责配置与查看；真正的消息收发在 `channel_webhooks`（webhook 型）或
后续的连接型 worker（长连接型）里。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.models.user import User
from app.schemas.app_channel import (
    ChannelTypeOut,
    GenericChannelCreate,
    GenericChannelMessageOut,
    GenericChannelOut,
    GenericChannelUpdate,
)
from app.services import app_channel_service as channel_service
from app.services import workflow_app_service as app_service
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/apps", tags=["工作流应用 · 通用渠道"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def _require_admin(ctx: TenantContext, perm: PermissionDep) -> None:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))


@router.get(
    "/channel-types",
    response_model=list[ChannelTypeOut],
    summary="已注册的渠道类型与能力",
)
def list_channel_types(
    ctx: TenantDep,
    perm: PermissionDep,
) -> list[ChannelTypeOut]:
    _require_admin(ctx, perm)
    return [ChannelTypeOut(**item) for item in channel_service.allowed_channel_types()]


@router.get(
    "/{app_id}/generic-channels",
    response_model=list[GenericChannelOut],
    summary="列出应用的通用渠道",
)
def list_generic_channels(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> list[GenericChannelOut]:
    _require_admin(ctx, perm)
    channels = channel_service.list_channels(db, tenant_id=ctx.tenant_id, app_id=app_id)
    return [GenericChannelOut(**channel_service.channel_out(item)) for item in channels]


@router.post(
    "/{app_id}/generic-channels",
    response_model=GenericChannelOut,
    status_code=status.HTTP_201_CREATED,
    summary="新建通用渠道",
)
def create_generic_channel(
    app_id: int,
    body: GenericChannelCreate,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> GenericChannelOut:
    _require_admin(ctx, perm)
    channel = channel_service.create_channel(
        db,
        tenant_id=ctx.tenant_id,
        app_id=app_id,
        user_id=user.id,
        channel_type=body.channel_type,
        display_name=body.display_name,
        config=body.config,
        input_field=body.input_field,
        image_field=body.image_field,
        document_field=body.document_field,
        reply_format=body.reply_format,
        is_enabled=body.is_enabled,
    )
    return GenericChannelOut(**channel_service.channel_out(channel))


@router.patch(
    "/generic-channels/{channel_id}",
    response_model=GenericChannelOut,
    summary="修改通用渠道",
)
def update_generic_channel(
    channel_id: int,
    body: GenericChannelUpdate,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> GenericChannelOut:
    _require_admin(ctx, perm)
    channel = channel_service.update_channel(
        db,
        tenant_id=ctx.tenant_id,
        channel_id=channel_id,
        user_id=user.id,
        display_name=body.display_name,
        config=body.config,
        input_field=body.input_field,
        image_field=body.image_field,
        document_field=body.document_field,
        reply_format=body.reply_format,
        is_enabled=body.is_enabled,
    )
    return GenericChannelOut(**channel_service.channel_out(channel))


@router.delete(
    "/generic-channels/{channel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除通用渠道",
)
def delete_generic_channel(
    channel_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> Response:
    _require_admin(ctx, perm)
    channel_service.delete_channel(db, tenant_id=ctx.tenant_id, channel_id=channel_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/generic-channels/{channel_id}/messages",
    response_model=list[GenericChannelMessageOut],
    summary="渠道消息记录（排错用）",
)
def list_generic_channel_messages(
    channel_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[GenericChannelMessageOut]:
    _require_admin(ctx, perm)
    rows = channel_service.list_messages(
        db, tenant_id=ctx.tenant_id, channel_id=channel_id, limit=limit
    )
    return [GenericChannelMessageOut(**channel_service.message_out(row)) for row in rows]
