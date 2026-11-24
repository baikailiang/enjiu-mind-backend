"""安全策略：基线合并、只收紧校验、运行下发。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_permission_context
from app.core.config import settings
from app.db.base_class import Base
from app.db.session import get_db
from app.main import app
from app.models.tenant import Tenant
from app.services import security_policy_service as svc
from app.services.permission_service import PermissionContext


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    import app.models.base as _models_base  # noqa: F401

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False,
                           expire_on_commit=False)
    session = Session()
    session.add(Tenant(id=1, name="租户一"))
    session.commit()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def baseline(monkeypatch):
    monkeypatch.setattr(
        settings,
        "SECURITY_BASELINE_JSON",
        '{"execution":{"shell":false},"read_only":true}',
    )
    monkeypatch.setattr(settings, "SECURITY_ENFORCE", True)


def test_tenant_cannot_loosen_baseline(db):
    with pytest.raises(svc.PolicyError) as exc:
        svc.save_policy(
            db, tenant_id=1, actor_id=1, scope="tenant", target_id="",
            payload={"execution": {"shell": True}},
        )
    assert exc.value.code == "cannot_loosen"

    row = svc.save_policy(
        db, tenant_id=1, actor_id=1, scope="tenant", target_id="",
        payload={"approval": {"required_for": ["shell"]}},
    )
    assert row.version == 1
    effective = svc.effective_tenant(db, 1)
    assert effective["execution"]["shell"] is False
    assert effective["read_only"] is True
    assert "shell" in effective["approval"]["required_for"]


def test_agent_policy_inherits_tenant(db):
    svc.save_policy(
        db, tenant_id=1, actor_id=1, scope="tenant", target_id="",
        payload={"tools": {"deny": ["web_fetch"]}},
    )
    row = svc.save_policy(
        db, tenant_id=1, actor_id=1, scope="agent", target_id="industry-analyst",
        payload={"tools": {"deny": ["web_fetch", "mcp_call"]}},
    )
    assert row.version == 1
    effective = svc.effective_agent(db, 1, "industry-analyst")
    assert set(effective["tools"]["deny"]) == {"web_fetch", "mcp_call"}

    with pytest.raises(svc.PolicyError):
        svc.save_policy(
            db, tenant_id=1, actor_id=1, scope="agent", target_id="industry-analyst",
            payload={"execution": {"shell": True}},
        )


def test_resolve_run_security(db):
    svc.save_policy(
        db, tenant_id=1, actor_id=1, scope="tenant", target_id="",
        payload={"approval": {"required_for": ["write"]}},
    )
    payload = svc.resolve_run_security(db, 1)
    assert payload["enabled"] is True
    assert payload["policy_version"] == "tenant-v1"
    assert payload["execution"]["shell"] is False
    assert payload["read_only"] is True
    assert "write" in payload["approval"]["required_for"]


def test_enforce_off_returns_empty(db, monkeypatch):
    monkeypatch.setattr(settings, "SECURITY_ENFORCE", False)
    assert svc.resolve_run_security(db, 1) == {}


def test_policy_endpoints(db):
    def _override_db():
        yield db

    def _override_ctx():
        return PermissionContext(user_id=1, tenant_id=1, tenant_role="admin")

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_permission_context] = _override_ctx
    client = TestClient(app)
    try:
        listed = client.get("/api/v1/security/policy")
        assert listed.status_code == 200
        assert listed.json()["tenant"]["execution"]["shell"] is False

        ok = client.put("/api/v1/security/policy", json={
            "settings": {"approval": {"required_for": ["shell"]}},
        })
        assert ok.status_code == 200
        assert ok.json()["version"] == 1

        loosen = client.put("/api/v1/security/policy", json={
            "settings": {"execution": {"shell": True}},
        })
        assert loosen.status_code == 400
        assert loosen.json()["detail"]["code"] == "cannot_loosen"
    finally:
        client.close()
        app.dependency_overrides.clear()

def test_network_policy_merge(db, monkeypatch):
    monkeypatch.setattr(
        settings,
        "SECURITY_BASELINE_JSON",
        '{"network":{"mode":"whitelist","allow_hosts":["a.com","b.com"]}}',
    )
    svc.save_policy(
        db, tenant_id=1, actor_id=1, scope="tenant", target_id="",
        payload={"network": {"mode": "whitelist", "allow_hosts": ["b.com"]}},
    )
    effective = svc.effective_tenant(db, 1)
    assert effective["network"] == {"mode": "whitelist", "allow_hosts": ["b.com"]}

    with pytest.raises(svc.PolicyError):
        svc.save_policy(
            db, tenant_id=1, actor_id=1, scope="tenant", target_id="",
            payload={"network": {"mode": "server-default"}},
        )
    assert svc.effective_tenant(db, 1)["network"]["mode"] == "whitelist"


def test_engine_agent_scope_and_preview(db):
    svc.save_policy(
        db, tenant_id=1, actor_id=1, scope="engine_agent", target_id="task-agent",
        payload={"tools": {"deny": ["bash"]}},
    )
    scoped = svc.resolve_run_security(db, 1, "task-agent")
    assert "bash" in scoped["tools"]["deny"]
    assert scoped["policy_version"].startswith("engine-task-agent-v")
    assert "bash" not in svc.resolve_run_security(db, 1)["tools"]["deny"]

    preview = svc.preview_policy(db, 1, "tenant", "", {"execution": {"shell": True}})
    assert preview["valid"] is False
    assert "execution.shell" in preview["changes"]


def test_mcp_server_policy_merge_and_filter(db):
    svc.save_policy(
        db, tenant_id=1, actor_id=1, scope="tenant", target_id="",
        payload={"mcp_servers": {"deny": ["测试环境 MCP"]}},
    )
    effective = svc.effective_tenant(db, 1)
    assert effective["mcp_servers"]["deny"] == ["测试环境 MCP"]

    from types import SimpleNamespace

    from app.api.v1.endpoints.agent_task_tools import _mcp_server_allowed

    scope = SimpleNamespace(security={
        "mcp_servers": {"allow": ["生产环境 MCP"], "deny": ["测试环境 MCP"]},
    })
    assert _mcp_server_allowed(scope, "生产环境 MCP") is True
    assert _mcp_server_allowed(scope, "测试环境 MCP") is False
    assert _mcp_server_allowed(scope, "其他 MCP") is False


def test_user_memory_privacy_overrides(db):
    from app.models.capture import UserCaptureSettings

    db.add(UserCaptureSettings(
        user_id=1, tenant_id=1,
        memory_recall_enabled=False, memory_capture_enabled=True,
    ))
    db.commit()
    payload = svc.resolve_run_security(db, 1, user_id=1)
    assert payload["memory"]["recall"] is False
    assert payload["memory"]["capture"] is True
