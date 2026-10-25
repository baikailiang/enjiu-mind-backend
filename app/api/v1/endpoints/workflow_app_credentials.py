"""工作流应用 · 扫码创建钉钉/飞书/企业微信机器人（仅组织管理员）。

这是「分享与接入」里的可选快捷入口；手动填写 App ID/Secret 的既有链路不变。
会话状态存 Redis，状态接口现场轮询平台，因此多进程部署也能工作。
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.models.user import User
from app.schemas.workflow_app import (
    WorkflowAppCredentialSessionOut,
    WorkflowAppCredentialStatusOut,
)
from app.services import app_credential_session_service as credential_service
from app.services import workflow_app_service as app_service
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/apps", tags=["工作流应用 · 扫码创建应用"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def _require_admin(ctx: TenantContext, perm: PermissionDep) -> None:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))


def _ensure_app(db: Session, ctx: TenantContext, app_id: int):
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用，请先启用应用")
    return app


def _raise_session_error(exc: Exception) -> None:
    if isinstance(exc, credential_service.CredentialSessionUnavailable):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, credential_service.CredentialRegistrationError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, credential_service.CredentialSessionError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


async def _start_session(
    *,
    db: Session,
    ctx: TenantContext,
    perm: PermissionDep,
    app_id: int,
    user_id: int,
    platform: str,
) -> WorkflowAppCredentialSessionOut:
    _require_admin(ctx, perm)
    _ensure_app(db, ctx, app_id)
    try:
        if platform == credential_service.PLATFORM_DINGTALK:
            data = await credential_service.create_dingtalk_session(
                tenant_id=ctx.tenant_id, app_id=app_id, user_id=user_id
            )
        elif platform == credential_service.PLATFORM_WECOM_BOT:
            data = await credential_service.create_wecom_session(
                tenant_id=ctx.tenant_id, app_id=app_id, user_id=user_id
            )
        else:
            data = await credential_service.create_feishu_session(
                tenant_id=ctx.tenant_id, app_id=app_id, user_id=user_id
            )
    except Exception as exc:  # noqa: BLE001
        _raise_session_error(exc)
    return WorkflowAppCredentialSessionOut(**data)


async def _session_status(
    *,
    db: Session,
    ctx: TenantContext,
    perm: PermissionDep,
    app_id: int,
    user_id: int,
    platform: str,
    session_id: str,
) -> WorkflowAppCredentialStatusOut:
    _require_admin(ctx, perm)
    _ensure_app(db, ctx, app_id)
    try:
        state = await credential_service.poll_session(
            tenant_id=ctx.tenant_id,
            app_id=app_id,
            user_id=user_id,
            platform=platform,
            session_id=session_id,
        )
        if state is None:
            raise HTTPException(status_code=404, detail="扫码会话不存在或已过期")
        data = credential_service.public_status(state)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        _raise_session_error(exc)
    return WorkflowAppCredentialStatusOut(**data)


async def _cancel_session(
    *,
    db: Session,
    ctx: TenantContext,
    perm: PermissionDep,
    app_id: int,
    user_id: int,
    platform: str,
    session_id: str,
) -> dict:
    _require_admin(ctx, perm)
    _ensure_app(db, ctx, app_id)
    try:
        ok = await credential_service.cancel_session(
            tenant_id=ctx.tenant_id,
            app_id=app_id,
            user_id=user_id,
            platform=platform,
            session_id=session_id,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_session_error(exc)
    if not ok:
        raise HTTPException(status_code=404, detail="扫码会话不存在或已过期")
    return {"msg": "ok"}


@router.post(
    "/{app_id}/dingtalk/create-app",
    response_model=WorkflowAppCredentialSessionOut,
    summary="扫码创建钉钉应用（返回二维码）",
)
async def start_dingtalk_create_app(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppCredentialSessionOut:
    return await _start_session(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_DINGTALK,
    )


@router.get(
    "/{app_id}/dingtalk/create-app/{session_id}",
    response_model=WorkflowAppCredentialStatusOut,
    summary="查询钉钉扫码创建状态",
)
async def get_dingtalk_create_app_status(
    app_id: int,
    session_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppCredentialStatusOut:
    return await _session_status(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_DINGTALK,
        session_id=session_id,
    )


@router.delete(
    "/{app_id}/dingtalk/create-app/{session_id}",
    summary="取消钉钉扫码创建",
)
async def cancel_dingtalk_create_app(
    app_id: int,
    session_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> dict:
    return await _cancel_session(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_DINGTALK,
        session_id=session_id,
    )


@router.post(
    "/{app_id}/feishu/create-app",
    response_model=WorkflowAppCredentialSessionOut,
    summary="扫码创建飞书应用（返回二维码）",
)
async def start_feishu_create_app(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppCredentialSessionOut:
    return await _start_session(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_FEISHU,
    )


@router.get(
    "/{app_id}/feishu/create-app/{session_id}",
    response_model=WorkflowAppCredentialStatusOut,
    summary="查询飞书扫码创建状态",
)
async def get_feishu_create_app_status(
    app_id: int,
    session_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppCredentialStatusOut:
    return await _session_status(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_FEISHU,
        session_id=session_id,
    )


@router.delete(
    "/{app_id}/feishu/create-app/{session_id}",
    summary="取消飞书扫码创建",
)
async def cancel_feishu_create_app(
    app_id: int,
    session_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> dict:
    return await _cancel_session(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_FEISHU,
        session_id=session_id,
    )


@router.post(
    "/{app_id}/wecom_bot/create-app",
    response_model=WorkflowAppCredentialSessionOut,
    summary="扫码创建企业微信机器人（返回二维码）",
)
async def start_wecom_create_bot(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppCredentialSessionOut:
    return await _start_session(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_WECOM_BOT,
    )


@router.get(
    "/{app_id}/wecom_bot/create-app/{session_id}",
    response_model=WorkflowAppCredentialStatusOut,
    summary="查询企业微信扫码创建状态",
)
async def get_wecom_create_bot_status(
    app_id: int,
    session_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppCredentialStatusOut:
    return await _session_status(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_WECOM_BOT,
        session_id=session_id,
    )


@router.delete(
    "/{app_id}/wecom_bot/create-app/{session_id}",
    summary="取消企业微信扫码创建",
)
async def cancel_wecom_create_bot(
    app_id: int,
    session_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> dict:
    return await _cancel_session(
        db=db,
        ctx=ctx,
        perm=perm,
        app_id=app_id,
        user_id=user.id,
        platform=credential_service.PLATFORM_WECOM_BOT,
        session_id=session_id,
    )
