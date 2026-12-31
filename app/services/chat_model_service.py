"""从模型中心解析可用于同步对话调用的 LLM 配置（技能草稿等管理功能复用）。"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ai_model import DEPLOY_TYPE_LOCAL, MODEL_TYPE_LLM
from app.services import ai_model_service, vlm_client

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LlmConfig:
    provider: str
    model: str
    api_base: str
    api_key: str


def resolve_chat_llm(
    db: Session, model_id: Optional[int] = None, *, tenant_id: Optional[int] = None
) -> LlmConfig:
    record = None
    if model_id is not None:
        record = ai_model_service.get_by_id(db, model_id)
        if record is not None and (
            record.model_type != MODEL_TYPE_LLM
            or not ai_model_service.usable_by(record, tenant_id)
            or not ai_model_service.is_model_usable(db, record, tenant_id)
        ):
            log.info("指定的大语言模型不可用（id=%s），回落到默认模型", model_id)
            record = None
    if record is None:
        record = ai_model_service.resolve_registered_model(
            db,
            MODEL_TYPE_LLM,
            tenant_id=tenant_id,
            model_name=settings.RAG_LLM_MODEL.strip() or None,
        )
    if record is None:
        raise RuntimeError("还没有可用的大语言模型：请到「学校管理端 → 模型」登记一个并设为默认")
    if str(getattr(record, "deploy_type", "")) == DEPLOY_TYPE_LOCAL:
        return LlmConfig(provider="custom", model=record.model_name, api_base=record.api_base, api_key=record.api_key)
    vendor = vlm_client.resolve_vendor(record.vendor, model=record.model_name, record=record)
    if not vendor.is_ready:
        missing = "、".join(vlm_client.missing_settings(vendor))
        raise RuntimeError(f"登记的「{record.name}」不完整（缺 {missing}），请先到「学校管理端 → 模型」补全")
    return LlmConfig(provider=vendor.key, model=vendor.model, api_base=vendor.api_base, api_key=vendor.api_key)
