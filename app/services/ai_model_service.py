"""
AI 模型登记的服务层：增删改查 + 默认模型的唯一性维护。

规则集中在这里，接口层只做参数校验与响应组装：

- 大语言模型与视觉模型只允许云厂商（`deploy_type=cloud`），向量模型两种都行；
- 云厂商模型必须选厂商，本地部署不允许带厂商；
- 同一个模型只能登记一次（见 `duplicate_of`，显示名称不参与判定）；
- 同一用途下只能有一个默认模型，设新的会自动把旧的取消；
- 密钥更新时不传等于不改（前端编辑时拿不到明文，只能拿到脱敏值）。
"""
import logging
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.models.ai_model import (
    DEPLOY_TYPE_CLOUD,
    DEPLOY_TYPE_LOCAL,
    MODEL_TYPE_EMBEDDING,
    AiModel,
)
from app.schemas.ai_model import AiModelCreate, AiModelUpdate
from app.services import model_catalog

log = logging.getLogger(__name__)

# 只有向量模型可以本地部署，另外两类必须走云厂商
LOCAL_CAPABLE_TYPES = (MODEL_TYPE_EMBEDDING,)


class ModelValidationError(ValueError):
    """配置不合法，由接口层转成 400。"""


def validate_payload(payload: AiModelCreate) -> None:
    """建之前先把「用途 × 部署方式 × 厂商」这三者的组合校验一遍。"""
    if (
        payload.deploy_type == DEPLOY_TYPE_LOCAL
        and payload.model_type not in LOCAL_CAPABLE_TYPES
    ):
        raise ModelValidationError("大语言模型与视觉模型只支持云厂商接入")

    if payload.deploy_type == DEPLOY_TYPE_CLOUD:
        if not payload.vendor:
            raise ModelValidationError("云厂商模型必须选择厂商")
        if payload.vendor not in model_catalog.VENDOR_MODELS:
            raise ModelValidationError(f"未知的云厂商：{payload.vendor}")
        if not payload.api_key.strip():
            raise ModelValidationError("云厂商模型必须填写 API Key")
    elif payload.vendor:
        raise ModelValidationError("本地部署的模型不需要选择厂商")

    if payload.model_type == MODEL_TYPE_EMBEDDING and not payload.dimension:
        raise ModelValidationError("向量模型必须填写向量维度")


def list_models(db: Session, *, model_type: Optional[str] = None) -> tuple[list[AiModel], int]:
    """列出模型，可按用途筛。默认模型排在最前，其余按创建时间倒序。"""
    stmt = select(AiModel)
    if model_type:
        stmt = stmt.where(AiModel.model_type == model_type)
    total: int = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(
        stmt.order_by(AiModel.is_default.desc(), AiModel.id.desc())
    ).all()
    return list(items), total


def get_by_id(db: Session, model_id: int) -> Optional[AiModel]:
    return db.get(AiModel, model_id)


def name_taken(
    db: Session, *, model_type: str, name: str, exclude_id: Optional[int] = None
) -> bool:
    """同一用途下显示名是否已被占用。"""
    stmt = select(AiModel.id).where(
        AiModel.model_type == model_type, AiModel.name == name
    )
    if exclude_id is not None:
        stmt = stmt.where(AiModel.id != exclude_id)
    return db.scalar(stmt) is not None


def duplicate_of(
    db: Session,
    *,
    model_type: str,
    deploy_type: str,
    vendor: str,
    model_name: str,
    api_base: str,
    exclude_id: Optional[int] = None,
) -> Optional[AiModel]:
    """同一个模型是否已经登记过，撞上了就把那条记录返回。

    判定口径与表上的 uq_ai_models_identity 一致：用途 + 部署方式 + 厂商 +
    模型名 + 接口地址。**显示名称不算**——改个显示名称再存一遍，调的还是同一个
    模型，那是重复登记。密钥也不算：同一个接口换把密钥仍然是同一个模型。
    """
    stmt = select(AiModel).where(
        AiModel.model_type == model_type,
        AiModel.deploy_type == deploy_type,
        AiModel.vendor == vendor,
        AiModel.model_name == model_name,
        AiModel.api_base == api_base,
    )
    if exclude_id is not None:
        stmt = stmt.where(AiModel.id != exclude_id)
    return db.scalars(stmt.limit(1)).first()


def _clear_other_defaults(db: Session, *, model_type: str, keep_id: Optional[int]) -> None:
    """把同用途下其他记录的 is_default 清掉，保证「一个用途一个默认」。"""
    stmt = (
        update(AiModel)
        .where(AiModel.model_type == model_type, AiModel.is_default.is_(True))
        .values(is_default=False)
        .execution_options(synchronize_session=False)
    )
    if keep_id is not None:
        stmt = stmt.where(AiModel.id != keep_id)
    db.execute(stmt)


def create(db: Session, payload: AiModelCreate) -> AiModel:
    """新建一条模型配置。该用途下还没有默认模型时，第一条自动设为默认。"""
    validate_payload(payload)

    has_any = db.scalar(
        select(func.count()).select_from(
            select(AiModel.id).where(AiModel.model_type == payload.model_type).subquery()
        )
    )
    is_default = payload.is_default or not has_any

    record = AiModel(
        name=payload.name,
        model_type=payload.model_type,
        deploy_type=payload.deploy_type,
        vendor=payload.vendor,
        model_name=payload.model_name,
        api_base=payload.api_base,
        api_key=payload.api_key.strip(),
        dimension=payload.dimension,
        is_default=is_default,
        enabled=payload.enabled,
        remark=payload.remark,
    )
    db.add(record)
    db.flush()
    if is_default:
        _clear_other_defaults(db, model_type=record.model_type, keep_id=record.id)
    db.commit()
    db.refresh(record)
    log.info(
        "已登记模型：id=%s 用途=%s 部署=%s 厂商=%s 模型=%s",
        record.id,
        record.model_type,
        record.deploy_type,
        record.vendor or "-",
        record.model_name,
    )
    return record


def update_model(db: Session, record: AiModel, payload: AiModelUpdate) -> AiModel:
    """更新。`api_key` 不传表示保留原密钥，传空串表示清空。"""
    data = payload.model_dump(exclude_unset=True)

    if "dimension" in data and record.model_type == MODEL_TYPE_EMBEDDING:
        if not data["dimension"]:
            raise ModelValidationError("向量模型必须填写向量维度")

    for field in ("name", "model_name", "api_base", "dimension", "enabled", "remark"):
        if field in data and data[field] is not None:
            setattr(record, field, data[field])

    # 密钥：没传就不动；传了（哪怕是空串）就按传的值覆盖
    if "api_key" in data and data["api_key"] is not None:
        new_key = data["api_key"].strip()
        if record.deploy_type == DEPLOY_TYPE_CLOUD and not new_key:
            raise ModelValidationError("云厂商模型必须填写 API Key")
        record.api_key = new_key

    if data.get("is_default"):
        record.is_default = True
        _clear_other_defaults(db, model_type=record.model_type, keep_id=record.id)
    elif "is_default" in data and data["is_default"] is False:
        record.is_default = False

    db.commit()
    db.refresh(record)
    return record


def set_default(db: Session, record: AiModel) -> AiModel:
    """把某条设为该用途下的默认模型。停用状态的不允许设默认。"""
    if not record.enabled:
        raise ModelValidationError("已停用的模型不能设为默认")
    _clear_other_defaults(db, model_type=record.model_type, keep_id=record.id)
    record.is_default = True
    db.commit()
    db.refresh(record)
    return record


def delete(db: Session, record: AiModel) -> None:
    """删除。删掉默认模型后，把同用途下剩余启用的第一条顶上来。"""
    was_default = record.is_default
    model_type = record.model_type
    db.delete(record)
    db.flush()

    if was_default:
        fallback = db.scalars(
            select(AiModel)
            .where(AiModel.model_type == model_type, AiModel.enabled.is_(True))
            .order_by(AiModel.id.desc())
            .limit(1)
        ).first()
        if fallback is not None:
            fallback.is_default = True
    db.commit()
