"""知识库向量模型解析与 embedding 调用配置的测试。"""
from types import SimpleNamespace

from app.core.config import settings
from app.services import embedding_client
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
