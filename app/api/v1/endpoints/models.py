"""
AI 模型管理接口。

- `GET /models/vendors` 厂商目录：前端选完厂商后自动填充接口地址、给出模型候选；
- `GET /models` 列表（可按用途筛）；
- `POST /models` 新建；
- `PUT /models/{id}` 更新（密钥不传即不改）；
- `POST /models/{id}/default` 设为该用途下激活的模型；
- `DELETE /models/{id}` 删除。

密钥只进不出：所有响应走 `AiModel.from_orm_model`，只给脱敏后的值。

**权限分两层，两层都过才放行**：

1. **权限码**（`_require_model_perm`）：查看 `model.read`、新建 `model.create`、
   修改 / 设为默认 `model.update`、删除 `model.delete`。判定轴是本组织角色
   （tenant_role：owner/admin 全量，member 只读，未加入成员名单者无权限）。
2. **归属**（`ctx.can_manage_model_row`）：模型默认是**组织私有**的 —— 甲组织
   管理员看不见也改不了乙组织的模型；只有平台超管显式共享的「平台级」模型
   （`tenant_id = 0`）对所有组织可见，但**只有超管能改**。

第 2 层是这次补上的：原先只有第 1 层，于是任何一个有 `model.update` 的账号都能
`PUT /models/{别的组织的id}` 把对方的 `api_base` 改到自己服务器上。
"""
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_db
from app.models.ai_model import MODEL_TYPES, PLATFORM_TENANT_ID
from app.schemas.ai_model import (
    AiModel,
    AiModelCreate,
    AiModelListResponse,
    AiModelUpdate,
)
from app.services import ai_model_service, model_catalog, permission_service
from app.services.permission_service import PermissionContext

log = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["模型管理"])


def _require_model_perm(db: Session, ctx: "PermissionContext", permission: str) -> None:
    """模型端点的权限码守卫：没有该权限一律 403。"""
    if permission not in permission_service.model_permissions_for(db, ctx):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="没有操作模型的权限",
        )


def _get_visible_or_404(db: Session, model_id: int, ctx: "PermissionContext"):
    """取一条当前用户**可见**的记录；看不见就 404。

    文案刻意与「真不存在」一模一样：403 等于承认「这个 id 有效、只是不归你」，
    而 `ai_models.id` 是自增整数可以直接枚举，那样接口就成了跨组织探测模型
    配置（有哪些模型、接口地址指向哪）的工具。同款口径见
    `workflow_engine.executors.knowledge._check_kb`。
    """
    record = ai_model_service.get_visible(db, model_id, ctx)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="模型不存在")
    return record


def _assert_can_manage(ctx: "PermissionContext", record) -> None:
    """归属层守卫：**看得见不等于改得动**。

    平台级模型对所有组织可见（那是它有意的），但只有超管能改 —— 这里回 403 而
    不是 404：记录本来就对请求者可见，装成不存在只会让人困惑，也没有额外信息
    可藏。别组织的记录在 `_get_visible_or_404` 那一步就已经是 404 了。
    """
    if not ctx.can_manage_model_row(record):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="平台级模型由平台超级管理员统一维护，组织管理员不能修改",
        )


def _audit(db: Session, ctx: "PermissionContext", action: str, record, **extra) -> None:
    """把模型配置的变动写进权限审计。

    加这一步之前模型的增删改**没有任何审计**（建角色都有）：模型记录里带着
    API Key 与接口地址，被谁改过、改成什么，是出事以后唯一能追的东西。
    """
    permission_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        action=action,
        target=f"ai_model:{record.id}",
        detail={
            "name": record.name,
            "model_type": record.model_type,
            "scope": (
                "platform" if int(record.tenant_id) == PLATFORM_TENANT_ID else "tenant"
            ),
            **extra,
        },
    )


@router.get("/vendors", summary="获取模型厂商目录")
def get_vendor_catalog(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> dict:
    """各类用途可选的云厂商、接口地址与推荐模型。

    前端的厂商下拉、接口地址自动填充、模型名候选全部取自这里，
    不在前端再维护一份，免得两边对不上。
    """
    _require_model_perm(db, ctx, permission_service.MODEL_PERM_READ)
    return model_catalog.catalog()


@router.get("", response_model=AiModelListResponse, summary="获取模型列表")
def list_models(
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
    model_type: Optional[str] = Query(
        default=None, description="按用途筛：embedding/llm/vlm/rerank"
    ),
) -> AiModelListResponse:
    """列出**当前用户可见**的模型：本组织的 + 平台级共享的。

    别组织登记的模型不会出现在这里，也就拿不到它的接口地址与名称。
    """
    _require_model_perm(db, ctx, permission_service.MODEL_PERM_READ)
    if model_type and model_type not in MODEL_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"未知的模型用途：{model_type}",
        )
    items, total = ai_model_service.list_models(db, ctx, model_type=model_type)
    return AiModelListResponse(
        items=[AiModel.from_orm_model(item, ctx) for item in items], total=total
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
    """新建模型。**归属由服务端决定**：默认落本组织，超管可显式建成平台级。"""
    _require_model_perm(db, ctx, permission_service.MODEL_PERM_CREATE)

    # 归属不接受请求体指定：组织管理员一律落本组织，只有平台超管能建平台级。
    # 做成请求参数就等于任何有 model.create 的账号都能往别的组织塞一条带自己
    # 密钥的模型，或者反过来把自己的记录挂到平台级上让所有人能用。
    tenant_id = int(ctx.tenant_id)
    if payload.share_platform:
        if not ctx.is_superuser:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="只有平台超级管理员可以创建全平台共享的模型",
            )
        tenant_id = PLATFORM_TENANT_ID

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
    _audit(db, ctx, "create_model", record)
    return AiModel.from_orm_model(record, ctx)


@router.put("/{model_id}", response_model=AiModel, summary="更新模型")
def update_model(
    model_id: int,
    payload: AiModelUpdate,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> AiModel:
    _require_model_perm(db, ctx, permission_service.MODEL_PERM_UPDATE)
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
    _audit(
        db,
        ctx,
        "update_model",
        record,
        changed=sorted(payload.model_dump(exclude_unset=True).keys()),
    )
    return AiModel.from_orm_model(record, ctx)


@router.post("/{model_id}/default", response_model=AiModel, summary="设为激活的模型")
def set_default_model(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> AiModel:
    _require_model_perm(db, ctx, permission_service.MODEL_PERM_UPDATE)
    record = _get_visible_or_404(db, model_id, ctx)
    _assert_can_manage(ctx, record)
    try:
        record = ai_model_service.set_default(db, record)
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    _audit(db, ctx, "set_default_model", record)
    return AiModel.from_orm_model(record, ctx)


@router.delete(
    "/{model_id}", status_code=status.HTTP_204_NO_CONTENT, summary="删除模型"
)
def delete_model(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    ctx: PermissionDep,
) -> None:
    _require_model_perm(db, ctx, permission_service.MODEL_PERM_DELETE)
    record = _get_visible_or_404(db, model_id, ctx)
    _assert_can_manage(ctx, record)
    snapshot = (record.id, record.name, record.model_type, int(record.tenant_id))
    ai_model_service.delete(db, record)
    permission_service.record_audit(
        db,
        tenant_id=ctx.tenant_id,
        actor_id=ctx.user_id,
        action="delete_model",
        target=f"ai_model:{snapshot[0]}",
        detail={
            "name": snapshot[1],
            "model_type": snapshot[2],
            "scope": "platform" if snapshot[3] == PLATFORM_TENANT_ID else "tenant",
        },
    )
