"""知识库向量模型解析与 embedding 调用配置的测试。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ai_model import AiModel
from app.models.knowledge import KnowledgeBase
from app.schemas.knowledge import KnowledgeBaseCreate
from app.services import ai_model_service, embedding_client, knowledge_service
from app.services.embedding_client import EmbeddingConfig


def test_config_from_model_uses_record_fields():
    record = SimpleNamespace(
        api_base=" http://x/v1 ", api_key=" k ", model_name="bge-m3", dimension=None
    )
    config = embedding_client.config_from_model(record)
    assert config.api_base == "http://x/v1"
    assert config.api_key == "k"
    assert config.model == "bge-m3"
    # 记录上没填维度时沿用 settings，与既有向量集合保持一致
    assert config.dimension == settings.EMBEDDING_DIM

    record_with_dim = SimpleNamespace(
        api_base="http://x/v1", api_key="", model_name="m", dimension=768
    )
    assert embedding_client.config_from_model(record_with_dim).dimension == 768


def test_is_configured_config_overrides_settings(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_API_BASE", "")
    # settings 没配地址：无配置时不可用；带知识库解析出的模型配置则可用
    assert embedding_client.is_configured() is False
    config = EmbeddingConfig(
        api_base="http://x/v1", api_key="", model="m", dimension=1024
    )
    assert embedding_client.is_configured(config) is True


def test_active_config_falls_back_to_settings(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_API_BASE", " http://env/v1 ")
    monkeypatch.setattr(settings, "EMBEDDING_MODEL", "env-model")
    active = embedding_client._active_config(None)
    assert active.api_base == "http://env/v1"
    assert active.model == "env-model"
    assert active.dimension == settings.EMBEDDING_DIM


@pytest.fixture()
def kb_db():
    """建 ai_models + knowledge_bases 两张表的内存库：测创建时的向量模型规则。"""
    engine = create_engine("sqlite://")
    AiModel.__table__.create(engine)
    KnowledgeBase.__table__.create(engine)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _add_embedding_model(db: Session, **overrides) -> AiModel:
    """插一条启用中的向量模型，返回它。"""
    data = dict(
        name="测试向量模型",
        model_type="embedding",
        deploy_type="cloud",
        vendor="qwen",
        model_name="text-embedding-v3",
        api_base="https://example.com/v1",
        api_key="sk-test",
        dimension=1024,
        is_default=False,
        enabled=True,
        remark="",
    )
    data.update(overrides)
    record = AiModel(**data)
    db.add(record)
    db.commit()
    return record


def test_create_requires_embedding_model(kb_db: Session):
    """创建知识库必须选定向量模型：不带 embedding_model_id 直接被拦。"""
    with pytest.raises(ai_model_service.ModelValidationError):
        knowledge_service.create(
            kb_db, KnowledgeBaseCreate(name="库", description="描述")
        )


def test_create_with_valid_embedding_model(kb_db: Session):
    """绑定了启用中的向量模型：创建成功，配置落库。"""
    model = _add_embedding_model(kb_db)
    kb = knowledge_service.create(
        kb_db,
        KnowledgeBaseCreate(name="库", description="描述", embedding_model_id=model.id),
    )
    assert kb.embedding_model_id == model.id


def test_create_rejects_disabled_model(kb_db: Session):
    """停用的模型不能绑给知识库。"""
    disabled = _add_embedding_model(kb_db, name="已停用", enabled=False)
    with pytest.raises(ai_model_service.ModelValidationError):
        knowledge_service.create(
            kb_db,
            KnowledgeBaseCreate(
                name="库", description="描述", embedding_model_id=disabled.id
            ),
        )


def test_update_allows_explicit_clear(kb_db: Session):
    """编辑路径不强制：显式传 null 清除本库配置（回退模型中心默认）仍放行。"""
    model = _add_embedding_model(kb_db)
    kb = knowledge_service.create(
        kb_db,
        KnowledgeBaseCreate(name="库", description="描述", embedding_model_id=model.id),
    )
    from app.schemas.knowledge import KnowledgeBaseUpdate

    updated = knowledge_service.update(
        kb_db,
        kb,
        KnowledgeBaseUpdate(name="改名", description="描述", embedding_model_id=None),
    )
    assert updated.embedding_model_id is None
