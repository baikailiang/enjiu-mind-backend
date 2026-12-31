"""
AI 模型管理接口。

- `GET /models/vendors` 厂商目录：前端选完厂商后自动填充接口地址、给出模型候选；
- `GET /models` 列表（用途 / 来源 / 授权 / 实际可用 / 关键词筛选）；
- `GET /models/{id}` 详情（含授权状态与实际可用）；
- `POST /models` 新建；
- `PUT /models/{id}` 更新（密钥不传即不改；平台模型的全局启停也走这里）；
- `POST /models/{id}/default` 设为该用途下激活的模型；
- `PUT /models/{id}/school-status` 学校侧启停本组织模型；
- `POST /models/{id}/test` + `GET /models/{id}/test-records` 接入测试；
- `DELETE /models/{id}` 删除。

密钥只进不出：所有响应走 `AiModel.from_orm_model`，只给脱敏后的值。

**权限分两层，两层都过才放行**：

1. **身份**（`_require_model_admin`）：模型模块只对学校管理员
   （`tenant_members.role` = owner/admin）开放；不再维护 model.* 权限码。
2. **归属**（`ctx.can_manage_model_row`）：本组织模型归本组织管理员；平台模型
   对学校**只读**，全局启停 / 授权 / 测试只由平台超管操作。
"""
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.models.ai_model import MODEL_TYPES, PLATFORM_TENANT_ID
from app.models.tenant import Tenant
from app.services import school_audit_service as audit
from app.schemas.ai_model import (
    AiModel,
    AiModelCreate,
    AiModelDetail,
    AiModelListResponse,
    AiModelUpdate,
    ModelTestResultOut,
    SchoolStatusUpdate,
)
from app.services import (
    ai_model_service,
    model_catalog,
    model_role_grant_service,
    model_test_service,
    permission_service,
    school_model_sync,
)
from app.services.permission_service import PermissionContext

log = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["模型管理"])


def _require_model_admin(ctx: "PermissionContext") -> None:
    """模型模块的身份守卫：只对学校管理员（owner/admin）开放。"""
    if not permission_service.is_school_admin(ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅学校管理员可管理模型",
        )


def _get_visible_or_404(db: Session, model_id: int, ctx: "PermissionContext"):
    """取一条当前用户**可见**的记录；看不见就 404。

    文案刻意与「真不存在」一模一样：403 等于承认「这个 id 有效、只是不归你」，
    而 `ai_models.id` 是自增整数可以直接枚举，那样接口就成了跨组织探测模型
    配置（有哪些模型、接口地址指向哪）的工具。
    """
    record = ai_model_service.get_visible(db, model_id, ctx)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="模型不存在")
    return record


def _assert_can_manage(ctx: "PermissionContext", record) -> None:
    """归属层守卫：**看得见不等于改得动**。

    平台级模型由外部平台同步维护，学校端一律只读 —— 这里回 403 而不是 404：
    记录本来就对请求者可见，装成不存在只会让人困惑。别组织的记录在
    `_get_visible_or_404` 那一步就已经是 404 了。
    """
    if not ctx.can_manage_model_row(record):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="平台级模型由外部平台同步维护，这里不能修改",
        )


def _model_response(
    db: Session,
    ctx: "PermissionContext",
    record,
    *,
    access_row=None,
    last_test_success=None,
) -> AiModel:
    """组装一条模型响应：授权状态、实际可用、各种 can_* 都在这里算。

    列表用批量的 `access_row` 传入，避免逐行查授权表；单条操作直接查一次。
    """
    is_platform = int(record.tenant_id or 0) == PLATFORM_TENANT_ID
    school_enabled = None
    if is_platform:
        if access_row is not None:
            access_status = ai_model_service.access_status_for_row(access_row)
            expires_at = access_row.expires_at
            remark = str(access_row.remark or "")
            school_enabled = bool(access_row.school_enabled)
        else:
            (
                access_status,
                expires_at,
                remark,
                school_enabled,
            ) = ai_model_service.platform_access_status(db, record.id, ctx.tenant_id)
        effective = (
            bool(record.enabled)
            and access_status == "authorized"
            and bool(school_enabled)
        )
    else:
        access_status, expires_at, remark = "own", None, ""
        effective = bool(record.enabled) and int(record.tenant_id) == int(ctx.tenant_id)

    can_manage = bool(ctx.can_manage_model_row(record))
    if is_platform:
        # 这个项目只有学校端：企业模型的学校启停由本组织管理员管理，
        # 平台全局启停与授权则是外部同步的只读信息
        can_govern = True
        can_test = False
    else:
        can_govern = can_manage
        can_test = can_manage

    source = "enterprise" if is_platform else "local"
    return AiModel.from_orm_model(
        record,
        ctx,
        source=source,
        authorization_status=access_status,
        authorization_expires_at=expires_at,
        authorization_remark=remark,
        effective_enabled=effective,
        can_govern=can_govern,
        can_test=can_test,
        last_test_success=last_test_success,
        school_enabled=school_enabled,
    )


def _is_platform(record) -> bool:
    return int(record.tenant_id or 0) == PLATFORM_TENANT_ID


@router.get("/vendors", summary="获取模型厂商目录")
def get_vendor_catalog(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    """各类用途可选的云厂商、接口地址与推荐模型。

    前端的厂商下拉、接口地址自动填充、模型名候选全部取自这里，
    不在前端再维护一份，免得两边对不上。
    """
    _require_model_admin(ctx)
    return model_catalog.catalog()


@router.get("", response_model=AiModelListResponse, summary="获取模型列表")
def list_models(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    model_type: Optional[str] = Query(
        default=None, description="按用途筛：embedding/llm/vlm/rerank"
    ),
    source: Optional[str] = Query(
        default=None, description="按来源筛：enterprise（企业模型）/ local（本地模型）"
    ),
    authorization: Optional[str] = Query(
        default=None,
        description="按本组织视角的授权状态筛：own/authorized/revoked/expired/none",
    ),
    enabled: Optional[bool] = Query(
        default=None, description="按实际可用（启用 + 授权）筛"
    ),
    q: Optional[str] = Query(default=None, description="按名称 / 模型名 / 厂商搜索"),
) -> AiModelListResponse:
    """列出**当前用户可见**的模型：本组织的 + 已授权给本组织的平台模型。

    别组织登记的模型、未授权给本组织的平台模型不会出现在这里，也就拿不到它的
    接口地址与名称。来源 / 授权 / 实际可用三个筛选都在服务层按同一套授权口径算。
    """
    _require_model_admin(ctx)
    school_model_sync.ensure_synced(db, ctx.tenant_id)
    if model_type and model_type not in MODEL_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"未知的模型用途：{model_type}",
        )
    if source and source not in ("enterprise", "local"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"未知的来源筛选：{source}",
        )
    if authorization and authorization not in (
        "own", "authorized", "revoked", "expired", "none"
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"未知的授权状态：{authorization}",
        )
    items, total = ai_model_service.list_models(
        db,
        ctx,
        model_type=model_type,
        q=q,
        source=source,
        authorization=authorization,
        enabled=enabled,
    )
    access_map = ai_model_service.access_map_for(db, items, ctx.tenant_id)
    # 本地模型的「接入状态」取最近一次测试结果；平台模型不看它，不查
    local_ids = [
        int(item.id)
        for item in items
        if int(item.tenant_id or 0) != PLATFORM_TENANT_ID
    ]
    test_map = (
        ai_model_service.latest_test_success_map(db, local_ids) if local_ids else {}
    )
    return AiModelListResponse(
        items=[
            _model_response(
                db,
                ctx,
                item,
                access_row=access_map.get(int(item.id)),
                last_test_success=test_map.get(int(item.id)),
            )
            for item in items
        ],
        total=total,
    )


@router.get("/{model_id}", response_model=AiModelDetail, summary="模型详情")
def get_model_detail(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> AiModelDetail:
    """详情：列表字段 + 授权统计（平台模型）/ 校内角色勾选（本组织模型）。"""
    _require_model_admin(ctx)
    school_model_sync.ensure_synced(db, ctx.tenant_id)
    record = _get_visible_or_404(db, model_id, ctx)
    is_platform = _is_platform(record)
    base = _model_response(
        db,
        ctx,
        record,
        last_test_success=(
            None
            if is_platform
            else ai_model_service.latest_test_success_map(db, [int(record.id)]).get(
                int(record.id)
            )
        ),
    )
    return AiModelDetail(
        **base.model_dump(),
        authorized_tenant_count=(
            ai_model_service.authorized_tenant_count(db, record.id)
            if is_platform
            else None
        ),
    )


@router.post(
    "",
    response_model=AiModel,
    status_code=status.HTTP_201_CREATED,
    summary="新增模型",
)
def create_model(
    payload: AiModelCreate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> AiModel:
    """新建模型。**归属由服务端决定**：一律落当前组织。"""
    _require_model_admin(ctx)

    # 归属不接受请求体指定：一律落当前组织。
    tenant_id = int(ctx.tenant_id)

    # 先查重复登记：同一个模型换个显示名称再存一遍不算新模型，这条比同名更根本，
    # 两条都撞时报它更能说清问题。**判定范围限本归属内** —— 别的组织配过同一个
    # 厂商同一个模型，不该挡住我们配自己的。
    duplicate = ai_model_service.duplicate_of(
        db,
        model_type=payload.model_type,
        deploy_type=payload.deploy_type,
        vendor=payload.vendor,
        model_name=payload.model_name,
        api_base=payload.api_base,
        tenant_id=tenant_id,
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"这个模型已经登记过了：「{duplicate.name}」。"
                "改显示名称不算新模型，需要调整就去编辑那一条"
            ),
        )
    if ai_model_service.name_taken(
        db, model_type=payload.model_type, name=payload.name, tenant_id=tenant_id
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"该用途下已存在同名模型：{payload.name}",
        )
    try:
        record = ai_model_service.create(
            db, payload, tenant_id=tenant_id, owner_id=ctx.user_id
        )
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="创建模型",
        target_type="ai_model",
        target_id=record.id,
        target_name=record.name,
        detail={
            "model_type": record.model_type,
            "deploy_type": record.deploy_type,
            "vendor": record.vendor,
            "model_name": record.model_name,
        },
    )
    return _model_response(db, ctx, record)


@router.put("/{model_id}", response_model=AiModel, summary="更新模型")
def update_model(
    model_id: int,
    payload: AiModelUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> AiModel:
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    _assert_can_manage(ctx, record)
    # 用途 / 部署方式 / 厂商创建后不可改，所以只有模型名和地址会把它改成另一条已存在的
    duplicate = ai_model_service.duplicate_of(
        db,
        model_type=record.model_type,
        deploy_type=record.deploy_type,
        vendor=record.vendor,
        model_name=payload.model_name or record.model_name,
        api_base=payload.api_base or record.api_base,
        tenant_id=record.tenant_id,
        exclude_id=record.id,
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"改成这个模型会和已登记的「{duplicate.name}」重复",
        )
    if payload.name and ai_model_service.name_taken(
        db,
        model_type=record.model_type,
        name=payload.name,
        tenant_id=record.tenant_id,
        exclude_id=record.id,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"该用途下已存在同名模型：{payload.name}",
        )
    try:
        record = ai_model_service.update_model(db, record, payload)
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="修改模型",
        target_type="ai_model",
        target_id=record.id,
        target_name=record.name,
        detail={"fields": sorted(payload.model_fields_set)},
    )
    return _model_response(db, ctx, record)


@router.post("/{model_id}/default", response_model=AiModel, summary="设为激活的模型")
def set_default_model(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> AiModel:
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    _assert_can_manage(ctx, record)
    try:
        record = ai_model_service.set_default(db, record)
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="切换默认模型",
        target_type="ai_model",
        target_id=record.id,
        target_name=record.name,
        detail={"model_type": record.model_type},
    )
    return _model_response(db, ctx, record)


@router.delete(
    "/{model_id}", status_code=status.HTTP_204_NO_CONTENT, summary="删除模型"
)
def delete_model(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> None:
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    _assert_can_manage(ctx, record)
    model_id, model_name = int(record.id), str(record.name)
    model_type = str(record.model_type)
    try:
        ai_model_service.delete(db, record)
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="删除模型",
        target_type="ai_model",
        target_id=model_id,
        target_name=model_name,
        detail={"model_type": model_type},
    )


# ── 学校侧启停 / 校内角色授权 ────────────────────────────────────────────────

@router.put(
    "/{model_id}/school-status",
    response_model=AiModel,
    summary="学校侧启停本组织模型",
)
def set_school_status(
    model_id: int,
    payload: SchoolStatusUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> AiModel:
    """启用 / 停用**本组织**的模型。

    平台模型对学校侧只读：这里是 403，学校管理员不能停用企业模型；平台模型的
    全局启停由平台超管走 `PUT /models/{id}`（带 enabled 字段）。
    停用当前默认模型会被拒绝，要求先切换默认。
    """
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    if not _is_platform(record):
        _assert_can_manage(ctx, record)
    try:
        record = ai_model_service.school_set_enabled(
            db, record, payload.enabled, tenant_id=ctx.tenant_id
        )
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="启用模型" if payload.enabled else "停用模型",
        target_type="ai_model",
        target_id=record.id,
        target_name=record.name,
        detail={"model_type": record.model_type, "enabled": bool(payload.enabled)},
    )
    return _model_response(db, ctx, record)


# ── 角色使用授权（独立功能：只维护 model_role_grants） ───────────────────────

class RoleGrantIn(BaseModel):
    role_ref: str = Field(..., min_length=1, max_length=128)


class RoleGrantOut(BaseModel):
    ref: str
    name: str
    granted: bool
    missing: bool = False


@router.get(
    "/{model_id}/role-grants",
    response_model=list[RoleGrantOut],
    summary="模型角色授权矩阵",
)
def list_model_role_grants(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> list[RoleGrantOut]:
    """角色目录 + 已授权记录。已授权但不在目录里的角色标 `missing=true`。"""
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    return [
        RoleGrantOut(**item)
        for item in model_role_grant_service.list_grants(
            db, ctx.tenant_id, int(record.id)
        )
    ]


@router.post(
    "/{model_id}/role-grants",
    response_model=RoleGrantOut,
    summary="开放模型给角色（幂等）",
)
def grant_model_role(
    model_id: int,
    payload: RoleGrantIn,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> RoleGrantOut:
    """角色必须在当前目录中；企业授权失效时不允许新增。"""
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    if not model_role_grant_service.model_allows_grant(db, record, ctx.tenant_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="企业授权已失效，暂时不能开放角色",
        )
    try:
        item = model_role_grant_service.grant(
            db,
            ctx.tenant_id,
            int(record.id),
            payload.role_ref,
            actor_id=ctx.user_id,
        )
    except model_role_grant_service.RoleNotInDirectoryError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_OPEN_SCOPE,
        action="开放给角色",
        target_type="ai_model",
        target_id=record.id,
        target_name=record.name,
        related_name=str(item.get("name") or payload.role_ref),
        detail={"role_ref": payload.role_ref},
    )
    return RoleGrantOut(**item)


@router.delete(
    "/{model_id}/role-grants",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="撤回角色授权（幂等）",
)
def revoke_model_role(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    role_ref: str = Query(..., min_length=1, max_length=128),
) -> None:
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    model_role_grant_service.revoke(db, ctx.tenant_id, int(record.id), role_ref)
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_OPEN_SCOPE,
        action="撤回授权",
        target_type="ai_model",
        target_id=record.id,
        target_name=record.name,
        related_name=role_ref,
        detail={"role_ref": role_ref},
    )


# ── 接入测试 ─────────────────────────────────────────────────────────────────

@router.post(
    "/{model_id}/test",
    response_model=ModelTestResultOut,
    summary="发起模型接入测试",
)
def test_model(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> ModelTestResultOut:
    """最小请求验证地址 / 密钥 / 模型名。

    - 平台模型：只有平台超管能测（学校侧不能测企业模型）；
    - 本组织模型：`model.test` + 管理归属。
    """
    record = _get_visible_or_404(db, model_id, ctx)
    if _is_platform(record):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="企业模型由平台统一维护，学校侧不能测试",
        )
    else:
        _require_model_admin(ctx)
        _assert_can_manage(ctx, record)
    row = model_test_service.execute_and_record(
        db, record, tenant_id=ctx.tenant_id, tested_by=ctx.user_id
    )
    audit.record(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        category=audit.CATEGORY_RESOURCE_CONFIG,
        action="测试模型",
        target_type="ai_model",
        target_id=record.id,
        target_name=record.name,
        detail={"model_type": record.model_type},
    )
    return ModelTestResultOut.model_validate(row)


@router.get(
    "/{model_id}/test-records",
    response_model=list[ModelTestResultOut],
    summary="模型接入测试记录",
)
def list_test_records(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> list[ModelTestResultOut]:
    _require_model_admin(ctx)
    record = _get_visible_or_404(db, model_id, ctx)
    return [
        ModelTestResultOut.model_validate(row)
        for row in ai_model_service.recent_test_results(db, record.id)
    ]
