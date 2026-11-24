"""工作流发布应用 API：管理、输入、运行与结果。"""
from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.api.v1.endpoints.workflows import get_tenant_context
from app.core import request_limits
from app.models.user import User
from app.models.workflow import WfAppMessageVote, WfWorkflow, WfWorkflowRun
from app.schemas.workflow_app import (
    WorkflowAppAdminOut,
    WorkflowAppAssetOut,
    WorkflowAppCreate,
    WorkflowAppInputAssetOut,
    WorkflowAppListOut,
    WorkflowAppMemoryOut,
    WorkflowAppMemoryUpdate,
    WorkflowAppOut,
    WorkflowAppRunRequest,
    WorkflowAppRunResult,
    WorkflowAppTokenOut,
    WorkflowAppUpdate,
)
from app.schemas.workflow import RunSummary
from app.services import workflow_app_service as app_service
from app.services import workflow_app_asset_service as asset_service
from app.services import workflow_input_service as assets
from app.services import workflow_memory_service as memory_service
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
        "prologue": app.prologue or "",
        "theme_color": app.theme_color or "",
        "logo_url": app.logo_url or "",
        "background_url": app.background_url or "",
        "user_avatar_url": app.user_avatar_url or "",
        "assistant_avatar_url": app.assistant_avatar_url or "",
        "disclaimer_text": app.disclaimer_text or "",
        "show_source": bool(app.show_source),
        "show_history": bool(app.show_history),
        "show_reasoning": bool(app.show_reasoning),
        "header_text_color": app.header_text_color or "",
        "locale": app.locale or "zh-CN",
        "show_user_avatar": bool(app.show_user_avatar),
        "show_assistant_avatar": bool(app.show_assistant_avatar),
        "float_icon_url": app.float_icon_url or "",
        "float_position": app_service.app_float_position(app),
        "float_draggable": bool(app.float_draggable),
        "show_execution_detail": bool(app.show_execution_detail),
        "guide_image_url": app.guide_image_url or "",
        "show_guide_image": bool(app.show_guide_image),
        "allow_share_conversation": bool(app.allow_share_conversation),
        "requires_access_code": bool(app.access_code_hash),
        "client_daily_limit": int(app.client_daily_limit or 0),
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
            access_code=app.access_code_plain,
            whitelist_enabled=bool(app.whitelist_enabled),
            whitelist=app_service.app_whitelist(app),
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


def _memory_app(db: Session, ctx: TenantContext, perm: PermissionDep, app_id: int):
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    if not app.is_enabled and not _admin(ctx, perm):
        raise HTTPException(status_code=404, detail="应用不存在或已停用")
    return app


def _memory_out(row: dict) -> WorkflowAppMemoryOut:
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
    return WorkflowAppMemoryOut(
        id=str(row.get("id") or ""),
        content=str(row.get("memory") or ""),
        type=category,
        type_label=memory_service.CATEGORY_LABELS.get(
            category, memory_service.CATEGORY_LABELS["other"]
        ),
        scope=str(metadata.get("scope") or ""),
        task_id=str(metadata.get("task_id") or ""),
        entity=str(metadata.get("entity") or ""),
        confidence=confidence,
        uncertain=memory_service.is_uncertain(row),
        status=str(metadata.get("status") or "active"),
        conflict=metadata.get("conflict") is True,
        revision=revision,
        source=str(metadata.get("source") or ""),
        created_at=str(row.get("created_at") or "") or None,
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
        prologue=body.prologue,
        theme_color=body.theme_color,
        logo_url=body.logo_url,
        background_url=body.background_url,
        user_avatar_url=body.user_avatar_url,
        assistant_avatar_url=body.assistant_avatar_url,
        disclaimer_text=body.disclaimer_text,
        show_source=body.show_source,
        show_history=body.show_history,
        show_reasoning=body.show_reasoning,
        header_text_color=body.header_text_color,
        locale=body.locale,
        show_user_avatar=body.show_user_avatar,
        show_assistant_avatar=body.show_assistant_avatar,
        float_icon_url=body.float_icon_url,
        float_position=body.float_position,
        float_draggable=body.float_draggable,
        show_execution_detail=body.show_execution_detail,
        guide_image_url=body.guide_image_url,
        show_guide_image=body.show_guide_image,
        allow_share_conversation=body.allow_share_conversation,
        access_code=body.access_code,
        whitelist_enabled=body.whitelist_enabled,
        whitelist=body.whitelist,
        client_daily_limit=body.client_daily_limit,
    )
    return _out(db, app, admin=True)


@router.get("/{app_id}/votes", summary="回答反馈列表")
def list_app_votes(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    counts = {
        str(vote): int(count)
        for vote, count in db.execute(
            select(WfAppMessageVote.vote, func.count())
            .where(WfAppMessageVote.app_id == int(app.id))
            .group_by(WfAppMessageVote.vote)
        ).all()
    }
    rows = db.scalars(
        select(WfAppMessageVote)
        .where(WfAppMessageVote.app_id == int(app.id))
        .order_by(WfAppMessageVote.created_at.desc())
        .limit(limit)
    ).all()
    return {
        "counts": counts,
        "items": [
            {
                "record_id": row.record_id,
                "vote": row.vote,
                "reason": row.reason,
                "created_at": row.created_at.isoformat() if row.created_at else "",
            }
            for row in rows
        ],
    }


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


@router.get(
    "/{app_id}/memories",
    response_model=list[WorkflowAppMemoryOut],
    summary="我在这个应用里的长期记忆",
)
async def list_app_memories(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> list[WorkflowAppMemoryOut]:
    if not memory_service.enabled():
        raise HTTPException(status_code=503, detail="长期记忆服务未配置")
    app = _memory_app(db, ctx, perm, app_id)
    try:
        rows = await memory_service.list_memories(
            ctx.tenant_id,
            user.id,
            task_id=f"workflow:{app.workflow_id}",
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return [_memory_out(row) for row in rows]


@router.patch(
    "/{app_id}/memories/{memory_id}",
    summary="修改一条长期记忆",
)
async def update_app_memory(
    app_id: int,
    memory_id: str,
    body: WorkflowAppMemoryUpdate,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> dict:
    if not memory_service.enabled():
        raise HTTPException(status_code=503, detail="长期记忆服务未配置")
    app = _memory_app(db, ctx, perm, app_id)
    try:
        updated = await memory_service.update_memory(
            ctx.tenant_id,
            user.id,
            memory_id,
            content=body.content,
            task_id=f"workflow:{app.workflow_id}",
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="记忆不存在或修改失败")
    return {"msg": "ok"}


@router.delete(
    "/{app_id}/memories/{memory_id}",
    summary="删除一条长期记忆",
)
async def delete_app_memory(
    app_id: int,
    memory_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> dict:
    if not memory_service.enabled():
        raise HTTPException(status_code=503, detail="长期记忆服务未配置")
    app = _memory_app(db, ctx, perm, app_id)
    try:
        deleted = await memory_service.delete_memory(
            ctx.tenant_id,
            user.id,
            memory_id,
            task_id=f"workflow:{app.workflow_id}",
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="记忆不存在或删除失败")
    return {"msg": "ok"}


@router.post(
    "/{app_id}/memories/{memory_id}/resolve",
    summary="采用冲突组里的这条记忆",
)
async def resolve_app_memory(
    app_id: int,
    memory_id: str,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    user: UserDep,
) -> dict:
    if not memory_service.enabled():
        raise HTTPException(status_code=503, detail="长期记忆服务未配置")
    app = _memory_app(db, ctx, perm, app_id)
    try:
        resolved = await memory_service.resolve_conflict(
            ctx.tenant_id,
            user.id,
            memory_id,
            task_id=f"workflow:{app.workflow_id}",
        )
    except memory_service.MemoryServiceError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not resolved:
        raise HTTPException(status_code=404, detail="记忆不存在或无法处理冲突")
    return {"msg": "ok"}


@router.get(
    "/{slug}/workflow-link",
    summary="应用对应的来源工作流（旧的 /apps/<slug> 地址跳转用）",
)
def app_workflow_link(slug: str, db: DbDep, ctx: TenantDep) -> dict:
    app = app_service.get_app_by_slug(db, ctx.tenant_id, slug)
    return {"workflow_id": int(app.workflow_id)}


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


@router.post(
    "/{app_id}/assets",
    response_model=WorkflowAppAssetOut,
    dependencies=[Depends(_enforce_upload_rate_limit)],
    summary="上传分享页品牌素材",
)
async def upload_app_asset(
    app_id: int,
    db: DbDep,
    ctx: TenantDep,
    perm: PermissionDep,
    purpose: Annotated[
        str,
        Form(description="logo/background/user_avatar/assistant_avatar/float_icon/guide_image"),
    ],
    file: Annotated[UploadFile, File(description="PNG/JPG/GIF/WEBP，小于 10MB")],
) -> WorkflowAppAssetOut:
    app_service.require_app_admin(ctx.role, bool(perm.is_superuser))
    app = app_service.get_app(db, ctx.tenant_id, app_id)
    data = await file.read(asset_service.MAX_ASSET_BYTES + 1)
    result = asset_service.save_app_asset(app, purpose=purpose, data=data)
    return WorkflowAppAssetOut(**result)
