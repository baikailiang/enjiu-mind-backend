"""知识库向量模型解析与 embedding 调用配置的测试。"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ai_model import AiModel
from app.models.knowledge import KnowledgeBase
from app.schemas.knowledge import KnowledgeBaseCreate
from app.services import (
    ai_model_service,
    embedding_client,
    knowledge_service,
    model_catalog,
)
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


def test_is_configured_requires_explicit_config():
    """没有配置就按「未接向量化」处理（让导入流程走完、状态标成未向量化）。"""
    assert embedding_client.is_configured() is False
    assert (
        embedding_client.is_configured(
            EmbeddingConfig(api_base="", api_key="", model="m", dimension=1024)
        )
        is False
    )
    assert (
        embedding_client.is_configured(
            EmbeddingConfig(api_base="http://x/v1", api_key="", model="m", dimension=1024)
        )
        is True
    )


def test_active_config_has_no_env_fallback():
    """环境变量兜底已删除：拿不到配置就报错，不再回落 settings 里的地址。"""
    with pytest.raises(RuntimeError, match="没有解析到向量模型"):
        embedding_client._active_config(None)

    config = EmbeddingConfig(
        api_base="http://x/v1", api_key="", model="m", dimension=1024
    )
    assert embedding_client._active_config(config) is config


def test_embed_texts_without_config_raises():
    """没解析到模型时直接报错，不会偷偷换个地址把向量算出来。"""
    with pytest.raises(RuntimeError, match="模型中心"):
        embedding_client.embed_texts(["一段文本"])

    from app.services import embedding_router

    with pytest.raises(RuntimeError, match="没有解析到向量模型"):
        embedding_router.embed_texts(["一段文本"])


def test_local_model_config_points_at_local_bge_m3():
    """全局共享的那几条链路（本体概念向量、概念对齐、宏观图谱）用本地 bge-m3。"""
    config = embedding_client.local_model_config()
    assert config.api_base == settings.LOCAL_EMBEDDING_API_BASE
    assert config.model == model_catalog.LOCAL_EMBEDDING_MODELS[0].value
    assert config.dimension == model_catalog.LOCAL_EMBEDDING_MODELS[0].dimension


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


def test_embed_texts_delegates_bailian_to_dashscope_sdk(monkeypatch):
    """阿里云百炼的向量模型只走 DashScope SDK：地址命中即转交，不发 OpenAI 兼容请求。"""
    from app.services import dashscope_embedding_client

    captured: dict = {}

    def fake_embed(texts, config=None):
        captured["texts"] = texts
        captured["config"] = config
        return [[0.1, 0.2, 0.3]]

    def no_http(*args, **kwargs):
        raise AssertionError("百炼向量不应走 OpenAI 兼容的 /embeddings 接口")

    monkeypatch.setattr(dashscope_embedding_client, "embed_texts", fake_embed)
    monkeypatch.setattr(embedding_client.httpx, "post", no_http)

    config = EmbeddingConfig(
        api_base="https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        api_key="sk-bailian",
        model="text-embedding-v4",
        dimension=1024,
    )
    vectors = embedding_client.embed_texts(["一段文本"], config)

    assert vectors == [[0.1, 0.2, 0.3]]
    assert captured["texts"] == ["一段文本"]
    # 交给 SDK 的是解析后的有效配置；地址形态由 SDK 侧换算成 `.../api/v1`
    assert captured["config"].api_base.endswith("/compatible-mode/v1")
    assert captured["config"].model == "text-embedding-v4"


def test_embed_texts_keeps_openai_compatible_for_other_vendors(monkeypatch):
    """非百炼地址不受影响：仍走 OpenAI 兼容接口（本次只改百炼这一家）。"""
    from app.services import dashscope_embedding_client

    def no_delegate(texts, config=None):
        raise AssertionError("非百炼地址不应转交 DashScope SDK")

    monkeypatch.setattr(dashscope_embedding_client, "embed_texts", no_delegate)

    calls: dict = {}

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"data": [{"index": 0, "embedding": [0.5, 0.5]}]}

    def fake_post(url, **kwargs):
        calls["url"] = url
        return _Resp()

    monkeypatch.setattr(embedding_client.httpx, "post", fake_post)

    config = EmbeddingConfig(
        api_base="http://127.0.0.1:9997/v1", api_key="", model="bge-m3", dimension=2
    )
    assert embedding_client.embed_texts(["x"], config) == [[0.5, 0.5]]
    assert calls["url"] == "http://127.0.0.1:9997/v1/embeddings"
