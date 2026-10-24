"""模型中心的重排序模型：只开放阿里云百炼，且只允许云厂商接入。

重排序模型没有向量维度，也不参与知识库建库；本文件只验证登记这一层——
目录里的厂商 / 模型候选、地址模板、校验与落库字段。
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.ai_model import (
    DEPLOY_TYPE_LOCAL,
    MODEL_TYPE_RERANK,
    AiModel,
)
from app.schemas.ai_model import AiModelCreate
from app.services import ai_model_service, model_catalog

TENANT_ID = 1
RERANK_MODEL = "qwen3.7-text-rerank"


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    AiModel.__table__.create(engine)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def rerank_payload(**overrides) -> AiModelCreate:
    data = {
        "name": "通义重排序",
        "model_type": MODEL_TYPE_RERANK,
        "deploy_type": "cloud",
        "vendor": "qwen",
        "model_name": RERANK_MODEL,
        "api_base": "https://llm-test.cn-beijing.maas.aliyuncs.com/api/v1",
        "api_key": "sk-test",
    }
    data.update(overrides)
    return AiModelCreate(**data)


def test_catalog_offers_rerank_only_from_qwen():
    """重排序页签只出现阿里云，候选就是官方文档里的 qwen3.7-text-rerank。"""
    rerank_type = next(
        t
        for t in model_catalog.catalog()["model_types"]
        if t["value"] == MODEL_TYPE_RERANK
    )
    assert rerank_type["label"] == "重排序"
    assert rerank_type["allow_local"] is False
    assert [v["value"] for v in rerank_type["vendors"]] == ["qwen"]

    vendor = rerank_type["vendors"][0]
    assert [m["value"] for m in vendor["models"]] == [RERANK_MODEL]
    # 百炼的业务空间端点 + 由用户填写的 WorkspaceId
    assert vendor["api_base"].endswith("/api/v1")
    assert "{WorkspaceId}" in vendor["api_base"]
    assert [v["name"] for v in vendor["api_base_vars"]] == ["WorkspaceId"]


def test_rerank_rejects_local_deployment():
    with pytest.raises(ai_model_service.ModelValidationError):
        ai_model_service.validate_payload(
            rerank_payload(deploy_type=DEPLOY_TYPE_LOCAL, vendor="")
        )


def test_rerank_requires_api_key():
    with pytest.raises(ai_model_service.ModelValidationError):
        ai_model_service.validate_payload(rerank_payload(api_key=""))


def test_create_rerank_record_has_no_dimension_and_becomes_default(db: Session):
    record = ai_model_service.create(db, rerank_payload(), tenant_id=TENANT_ID)
    assert record.model_type == MODEL_TYPE_RERANK
    assert record.dimension is None
    assert record.is_default is True


def test_rerank_is_a_known_model_type():
    """列表筛选靠 MODEL_TYPES 白名单；漏掉 rerank 会让它查不出来。"""
    from app.models.ai_model import MODEL_TYPES

    assert MODEL_TYPE_RERANK in MODEL_TYPES
