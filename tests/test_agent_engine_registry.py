"""租户级 agent-engine 实例解析。"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import secret_box
from app.core.config import settings
from app.db.base_class import Base
from app.models.agent_engine import AgentEngineInstance
from app.models.tenant import Tenant
from app.services import agent_engine_registry


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    import app.models.base as _models_base  # noqa: F401

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(
        bind=engine, autocommit=False, autoflush=False, expire_on_commit=False
    )
    session = Session()
    session.add(Tenant(id=1, name="租户一"))
    session.add(Tenant(id=2, name="租户二"))
    session.commit()
    try:
        yield session
    finally:
        session.close()


def test_tenant_mapping_overrides_global(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ENGINE_URL", "http://global:9000")
    monkeypatch.setattr(settings, "AGENT_ENGINE_TOKEN", "global-token")
    agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9001/",
        token="tenant-token",
        name="租户一引擎",
    )

    target = agent_engine_registry.resolve_target(db, 1)
    assert target is not None
    assert target.instance_id is not None
    assert target.base_url == "http://tenant-1:9001"
    assert target.token == "tenant-token"

    fallback = agent_engine_registry.resolve_target(db, 2)
    assert fallback is not None
    assert fallback.instance_id is None
    assert fallback.base_url == "http://global:9000"
    assert fallback.token == "global-token"


def test_disabled_mapping_does_not_fall_back_to_global(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_ENGINE_URL", "http://global:9000")
    agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9001",
        token="tenant-token",
        enabled=False,
    )
    assert agent_engine_registry.resolve_target(db, 1) is None


def test_upsert_keeps_existing_token_when_omitted(db):
    row = agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9001",
        token="first-token",
    )
    before = row.token_encrypted
    agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9002",
        token=None,
    )
    row = agent_engine_registry.get_instance(db, 1)
    assert row is not None
    assert row.base_url == "http://tenant-1:9002"
    assert row.token_encrypted == before
    assert secret_box.decrypt_secret(row.token_encrypted) == "first-token"


def test_invalid_base_url_rejected(db):
    with pytest.raises(ValueError):
        agent_engine_registry.upsert_instance(
            db,
            tenant_id=1,
            base_url="ftp://bad",
            token="token",
        )


def test_same_tenant_has_document_and_task_engines(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_ENGINE_URL", "")
    doc = agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9001",
        token="doc-token",
        purpose="document",
    )
    task = agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9002",
        token="task-token",
        purpose="task",
        agent_id="task-agent",
    )
    assert doc.id != task.id

    doc_target = agent_engine_registry.resolve_target(db, 1)
    task_target = agent_engine_registry.resolve_task_target(db, 1)
    assert doc_target is not None and doc_target.base_url.endswith("9001")
    assert task_target is not None and task_target.base_url.endswith("9002")
    assert task_target.agent_id == "task-agent"

    rows = agent_engine_registry.list_instances(db)
    assert {(row.tenant_id, row.purpose) for row in rows} == {
        (1, "document"),
        (1, "task"),
    }

    assert agent_engine_registry.delete_instance(db, 1, "document") is True
    assert agent_engine_registry.get_instance(db, 1, "document") is None
    assert agent_engine_registry.get_instance(db, 1, "task") is not None


def test_disabled_task_mapping_does_not_fall_back_to_document(db, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_TASK_ENGINE_URL", "")
    agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9001",
        token="doc-token",
        purpose="document",
    )
    agent_engine_registry.upsert_instance(
        db,
        tenant_id=1,
        base_url="http://tenant-1:9002",
        token="task-token",
        purpose="task",
        enabled=False,
    )
    assert agent_engine_registry.resolve_target(db, 1) is not None
    assert agent_engine_registry.resolve_task_target(db, 1) is None


def test_invalid_purpose_rejected(db):
    with pytest.raises(ValueError):
        agent_engine_registry.upsert_instance(
            db,
            tenant_id=1,
            base_url="http://tenant-1:9001",
            token="token",
            purpose="other",
        )
