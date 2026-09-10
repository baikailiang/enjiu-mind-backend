"""
AI 模型管理接口。

- `GET /models/vendors` 厂商目录：前端选完厂商后自动填充接口地址、给出模型候选；
- `GET /models` 列表（可按用途筛）；
- `POST /models` 新建；
- `PUT /models/{id}` 更新（密钥不传即不改）；
- `POST /models/{id}/default` 设为该用途下激活的模型；
- `DELETE /models/{id}` 删除。

密钥只进不出：所有响应走 `AiModel.from_orm_model`，只给脱敏后的值。
"""
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db
from app.models.ai_model import MODEL_TYPES
from app.models.user import User
from app.schemas.ai_model import (
    AiModel,
    AiModelCreate,
    AiModelListResponse,
    AiModelUpdate,
)
from app.services import ai_model_service, model_catalog

log = logging.getLogger(__name__)

router = APIRouter(prefix="/models", tags=["模型管理"])


@router.get("/vendors", summary="获取模型厂商目录")
def get_vendor_catalog(
    _: Annotated[User, Depends(get_current_active_user)],
) -> dict:
    """三类用途各自可选的云厂商、接口地址与推荐模型。

    前端的厂商下拉、接口地址自动填充、模型名候选全部取自这里，
    不在前端再维护一份，免得两边对不上。
    """
    return model_catalog.catalog()


@router.get("", response_model=AiModelListResponse, summary="获取模型列表")
def list_models(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
    model_type: Optional[str] = Query(
        default=None, description="按用途筛：embedding/llm/vlm"
    ),
) -> AiModelListResponse:
    if model_type and model_type not in MODEL_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"未知的模型用途：{model_type}",
        )
    items, total = ai_model_service.list_models(db, model_type=model_type)
    return AiModelListResponse(
        items=[AiModel.from_orm_model(item) for item in items], total=total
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
    _: Annotated[User, Depends(get_current_active_user)],
) -> AiModel:
    # 先查重复登记：同一个模型换个显示名称再存一遍不算新模型，这条比同名更根本，
    # 两条都撞时报它更能说清问题
    duplicate = ai_model_service.duplicate_of(
        db,
        model_type=payload.model_type,
        deploy_type=payload.deploy_type,
        vendor=payload.vendor,
        model_name=payload.model_name,
        api_base=payload.api_base,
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
        db, model_type=payload.model_type, name=payload.name
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"该用途下已存在同名模型：{payload.name}",
        )
    try:
        record = ai_model_service.create(db, payload)
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return AiModel.from_orm_model(record)


def _get_or_404(db: Session, model_id: int):
    record = ai_model_service.get_by_id(db, model_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="模型不存在"
        )
    return record


@router.put("/{model_id}", response_model=AiModel, summary="更新模型")
def update_model(
    model_id: int,
    payload: AiModelUpdate,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> AiModel:
    record = _get_or_404(db, model_id)
    # 用途 / 部署方式 / 厂商创建后不可改，所以只有模型名和地址会把它改成另一条已存在的
    duplicate = ai_model_service.duplicate_of(
        db,
        model_type=record.model_type,
        deploy_type=record.deploy_type,
        vendor=record.vendor,
        model_name=payload.model_name or record.model_name,
        api_base=payload.api_base or record.api_base,
        exclude_id=record.id,
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"改成这个模型会和已登记的「{duplicate.name}」重复",
        )
    if payload.name and ai_model_service.name_taken(
        db, model_type=record.model_type, name=payload.name, exclude_id=record.id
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
    return AiModel.from_orm_model(record)


@router.post("/{model_id}/default", response_model=AiModel, summary="设为激活的模型")
def set_default_model(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> AiModel:
    record = _get_or_404(db, model_id)
    try:
        record = ai_model_service.set_default(db, record)
    except ai_model_service.ModelValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return AiModel.from_orm_model(record)


@router.delete(
    "/{model_id}", status_code=status.HTTP_204_NO_CONTENT, summary="删除模型"
)
def delete_model(
    model_id: int,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[User, Depends(get_current_active_user)],
) -> None:
    record = _get_or_404(db, model_id)
    ai_model_service.delete(db, record)
