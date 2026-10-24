"""工作流发布应用 API：管理、输入、运行与结果。"""
from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.core import request_limits
from app.models.user import User
from app.models.workflow import WfWorkflow, WfWorkflowRun
from app.schemas.workflow_app import (
    WorkflowAppAdminOut,
    WorkflowAppCreate,
    WorkflowAppInputAssetOut,
    WorkflowAppListOut,
    WorkflowAppOut,
    WorkflowAppRunRequest,
    WorkflowAppRunResult,
    WorkflowAppTokenOut,
    WorkflowAppUpdate,
)
from app.schemas.workflow import RunSummary
from app.services import workflow_app_service as app_service
from app.services import workflow_input_service as assets
from app.services.workflow_service import TenantContext

router = APIRouter(prefix="/apps", tags=["工作流应用"])

DbDep = Annotated[Session, Depends(get_db)]
UserDep = Annotated[User, Depends(get_current_active_user)]
TenantDep = Annotated[TenantContext, Depends(get_tenant_context)]


def _admin(ctx: TenantContext, perm: PermissionDep) -> bool:
    return app_service.is_app_admin(ctx.role, bool(perm.is_superuser))


def _workflow_name(db: Session, workflow_id: int) -> str:
    """来源工作流的名字（删掉工作流后应用会先被清理，这里兜底成空串）。"""
    row = db.execute(select(WfWorkflow.name).where(WfWorkflow.id == int(workflow_id))).first()
    return str(row[0]) if row and row[0] else ""


def _workflow_names(db: Session, apps: list) -> dict[int, str]:
    """列表用：一次查完，避免每条应用都单独查一次工作流名。"""
    ids = {int(app.workflow_id) for app in apps if getattr(app, "workflow_id", None)}
    if not ids:
        return {}
    rows = db.execute(select(WfWorkflow.id, WfWorkflow.name).where(WfWorkflow.id.in_(ids))).all()
    return {int(wid): str(name) for wid, name in rows if name}


def _out(
    db: Session,
    app,
    *,
    admin: bool = False,
    workflow_name: Optional[str] = None,
) -> WorkflowAppOut:
    payload = {
        "id": app.id,
        "name": app.name,
        # None = 调用方没查过，这里补一次；空串 = 查过但确实没有（不再重复查）
        "workflow_name": (
            _workflow_name(db, app.workflow_id) if workflow_name is None else workflow_name
        ),
        "description": app.description,
        "icon": app.icon,
        "slug": app.slug,
        "version": app.version,
        "is_enabled": app.is_enabled,
        "access_mode": app.access_mode,
        "inputs": app_service.input_fields(db, app),
        "stream_nodes": app_service.stream_nodes(db, app),
        "created_at": app.created_at,
    }
    if admin:
        return WorkflowAppAdminOut(
            **payload,
            workflow_id=app.workflow_id,
            version_id=app.version_id,
            created_by=app.created_by,
            updated_at=app.updated_at,
            access_token_prefix=app.access_token_prefix,
            access_token=app.access_token_plain,
            run_as_user_id=app.run_as_user_id,
            daily_run_limit=int(app.daily_run_limit or 0),
        )
    return WorkflowAppOut(**payload)


def _enforce_run_rate_limit(ctx: TenantDep, user: UserDep) -> None:
    request_limits.enforce_rate_limit(
        f"wf:app-run:{ctx.tenant_id}:{user.id}",
        limiter=request_limits.get_run_limiter(),
    )


def _enforce_upload_rate_limit(ctx: TenantDep, user: UserDep) -> None:
    request_limits.enforce_rate_limit(
        f"wf:app-upload:{ctx.tenant_id}:{user.id}",
        limiter=request_limits.get_upload_limiter(),
    )


@router.get("", response_model=list[WorkflowAppListOut], summary="可用的工作流应用")
def list_apps(
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    include_disabled: bool = Query(default=False),
) -> list[WorkflowAppListOut]:
    admin = _admin(ctx, perm)
    apps = app_service.list_apps(
        db, ctx.tenant_id, include_disabled=include_disabled and admin
    )
    names = _workflow_names(db, apps)
    return [
        _out(db, app, admin=admin, workflow_name=names.get(int(app.workflow_id), ""))
        for app in apps
    ]


@router.post(
    "",
    response_model=WorkflowAppAdminOut,
    status_code=status.HTTP_201_CREATED,
    summary="从已发布版本创建应用",
)
def create_app(
    body: WorkflowAppCreate,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> WorkflowAppAdminOut:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app = app_service.create_app(
        db,
        tenant_id=ctx.tenant_id,
        user_id=user.id,
        workflow_id=body.workflow_id,
        name=body.name,
        description=body.description,
        icon=body.icon,
    )
    return _out(db, app, admin=True)


@router.patch("/{app_id}", response_model=WorkflowAppAdminOut, summary="更新应用")
def update_app(
    app_id: int,
    body: WorkflowAppUpdate,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> WorkflowAppAdminOut:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app = app_service.update_app(
        db,
        tenant_id=ctx.tenant_id,
        app_id=app_id,
        name=body.name,
        description=body.description,
        icon=body.icon,
        is_enabled=body.is_enabled,
        run_as_user_id=body.run_as_user_id,
        daily_run_limit=body.daily_run_limit,
        refresh_version=body.refresh_version,
    )
    return _out(db, app, admin=True)


@router.delete("/{app_id}", summary="删除应用")
def delete_app(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> dict:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app_service.delete_app(db, tenant_id=ctx.tenant_id, app_id=app_id)
    return {"msg": "ok"}


@router.post("/{app_id}/token", response_model=WorkflowAppTokenOut, summary="生成应用公开访问令牌")
def issue_token(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> WorkflowAppTokenOut:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app, token = app_service.issue_access_token(db, tenant_id=ctx.tenant_id, app_id=app_id)
    return WorkflowAppTokenOut(
        token=token,
        token_prefix=app.access_token_prefix or token[:10],
        access_mode=app.access_mode,
    )


@router.delete("/{app_id}/token", response_model=WorkflowAppAdminOut, summary="撤销应用公开访问令牌")
def revoke_token(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> WorkflowAppAdminOut:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app = app_service.revoke_access_token(db, tenant_id=ctx.tenant_id, app_id=app_id)
    return _out(db, app, admin=True)


@router.get("/{app_id}/runs", response_model=list[RunSummary], summary="应用运行审计")
def list_app_runs(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[RunSummary]:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    runs = db.scalars(
        select(WfWorkflowRun)
        .where(
            WfWorkflowRun.tenant_id == ctx.tenant_id,
            WfWorkflowRun.workflow_id == app.workflow_id,
            WfWorkflowRun.app_id == app.id,
        )
        .order_by(WfWorkflowRun.id.desc())
        .limit(limit)
    ).all()
    return [RunSummary.model_validate(run) for run in runs]


@router.get("/{slug}", response_model=WorkflowAppOut, summary="应用详情与输入表单")
def get_app(
    slug: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
) -> WorkflowAppOut:
    app = app_service.get_app_by_slug(db, ctx.tenant_id, slug)
    if not app.is_enabled and not _admin(ctx, perm):
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    return _out(db, app)


@router.post(
    "/{slug}/run",
    response_model=WorkflowAppRunResult,
    dependencies=[Depends(_enforce_run_rate_limit)],
    summary="运行应用固定版本",
)
async def run_app(
    slug: str,
    body: WorkflowAppRunRequest,
    ctx: TenantDep,
    user: UserDep,
) -> WorkflowAppRunResult:
    result = await app_service.run_app(
        tenant_id=ctx.tenant_id,
        user_id=user.id,
        slug=slug,
        inputs=body.inputs,
        conversation_id=body.conversation_id,
    )
    return WorkflowAppRunResult(**result)


@router.post(
    "/{slug}/inputs",
    response_model=WorkflowAppInputAssetOut,
    dependencies=[Depends(_enforce_upload_rate_limit)],
    summary="上传应用运行输入文件",
)
async def upload_app_input(
    slug: str,
    db: DbDep,
    ctx: TenantDep,
    user: UserDep,
    kind: Annotated[str, Form(description="document 或 image")],
    file: Annotated[UploadFile, File(description="待上传的文档 / 图片")],
) -> WorkflowAppInputAssetOut:
    normalized_kind = (kind or "").strip().lower()
    if normalized_kind not in assets.ASSET_KINDS:
        raise HTTPException(status_code=400, detail="kind 只能是 document 或 image")
    app = app_service.get_app_by_slug(db, ctx.tenant_id, slug)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    max_bytes = assets.max_bytes_for_kind(normalized_kind)
    if file.size is not None and file.size > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过上限 {max_bytes // 1024 // 1024}MB",
        )
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"文件超过上限 {max_bytes // 1024 // 1024}MB",
        )
    try:
        asset = app_service.store_app_input(
            db,
            tenant_id=ctx.tenant_id,
            user_id=user.id,
            slug=slug,
            kind=normalized_kind,
            filename=file.filename or "file",
            data=data,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一返回上传失败，不把存储细节暴露给用户
        raise HTTPException(status_code=503, detail="文件保存失败，请稍后重试") from exc
    return WorkflowAppInputAssetOut(
        asset_id=asset.id,
        kind=asset.kind,
        name=asset.original_name,
        content_type=asset.content_type,
        size=asset.size_bytes,
        ref=f"asset://{asset.id}",
        expires_at=asset.expires_at,
    )
