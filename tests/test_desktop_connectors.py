from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.api.deps import get_permission_context
from app.api.v1.endpoints import desktop_connectors as api
from app.core.config import settings
from app.db.session import get_db
from app.models.desktop_connector import DesktopConnectorAttempt, DesktopConnectorBinding
from app.models.user import User


@pytest.fixture
def connector(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'connectors.sqlite'}")
    for model in (User, DesktopConnectorBinding, DesktopConnectorAttempt):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(User(id=7, username="teacher", hashed_password="unused", tenant_id=3))
        db.commit()

    def database():
        with Session(engine) as db:
            yield db

    def context(request: Request):
        return SimpleNamespace(tenant_id=int(request.headers.get("test-tenant", "3")),
                               user_id=int(request.headers.get("test-user", "7")))

    def credentials(**kwargs):
        assert "code_verifier" in kwargs or kwargs["refresh_token"] == "refresh"
        return {"access": "new-access" if "refresh_token" in kwargs else "access",
                "refresh": "refresh", "expires": api.now() + 3600,
                "refresh_expires": api.now() + 7200}

    monkeypatch.setattr(settings, "DESKTOP_GITHUB_CLIENT_ID", "test-app")
    monkeypatch.setattr(settings, "DESKTOP_GITHUB_CLIENT_SECRET", "test-secret")
    monkeypatch.setattr(settings, "DESKTOP_GITHUB_CALLBACK_URL",
                        "https://example.test/api/v1/desktop-connectors/github/callback")
    monkeypatch.setattr(settings, "DESKTOP_GITHUB_DISABLED_TENANTS", "")
    monkeypatch.setattr(api.permission_service, "resolve_permission_context",
                        lambda db, user: SimpleNamespace(tenant_id=user.tenant_id))
    monkeypatch.setattr(api.github, "exchange", credentials)
    monkeypatch.setattr(api.github, "account", lambda token: "teacher-gh")
    monkeypatch.setattr(api.github, "revoke", lambda token: None)
    source = {"repository": "team/course", "path": "README.md", "version": "a" * 40}
    monkeypatch.setattr(api.github, "readme", lambda token, repository: source)
    monkeypatch.setattr(api.github, "read_document", lambda token, document: {**document, "text": "课程资料"})
    monkeypatch.setattr(api.github, "repositories", lambda token: ["team/course"])

    app = FastAPI()
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_permission_context] = context
    app.include_router(api.router)
    app.include_router(api.callback_router)
    with TestClient(app, base_url="http://testserver/desktop-connectors/") as client:
        yield client, engine
    engine.dispose()


def start(client):
    response = client.post("github/authorize")
    assert response.status_code == 200, response.text
    attempt = response.json()
    params = parse_qs(urlsplit(attempt["url"]).query)
    assert params["code_challenge_method"] == ["S256"]
    return attempt["id"], params["state"][0]


def login(client):
    attempt, state = start(client)
    assert client.get("github/callback", params={"state": state, "code": "code"}).status_code == 200
    assert client.get(f"attempts/{attempt}").json() == {"status": "completed"}
    assert client.get("github/callback", params={"state": state, "code": "code"}).status_code == 400
    return client.get("catalog").json()[0]["bindingId"]


def test_selected_document_browse_revocation_and_identity_scope(connector):
    client, engine = connector
    binding = login(client)
    with Session(engine) as db:
        assert "access" not in db.get(DesktopConnectorBinding, binding).credential
        assert db.scalar(select(DesktopConnectorAttempt)).verifier is None

    source = client.post(f"bindings/{binding}/document", json={"repository": "team/course"}).json()
    grant = client.post("task-grants", json={"bindingId": binding, "sources": [source["ref"]]}).json()["grant"]
    read = {"grant": grant, "tool": "github_read_document", "document": "document-1"}
    assert client.post("calls", json=read).json()["text"] == "课程资料"
    assert client.post("calls", json={**read, "document": "document-2"}).status_code == 403
    assert client.post("calls", json={**read, "tool": "github_list_repositories"}).status_code == 403
    assert client.post("calls", json=read, headers={"test-user": "9"}).status_code == 403
    assert client.post("calls", json=read, headers={"test-tenant": "9"}).status_code == 403
    assert client.delete("github/binding").json() == {"upstreamRevoked": True}
    assert client.post("calls", json=read).status_code == 409
    new_binding = login(client)
    assert new_binding != binding
    assert client.post("task-grants", json={"bindingId": new_binding, "sources": [source["ref"]]}).status_code == 403


def test_disabled_tenant_cancellation_and_refresh(connector, monkeypatch):
    client, _ = connector
    attempt, state = start(client)
    assert client.get("github/callback", params={"state": state, "error": "access_denied"}).status_code == 200
    assert client.get(f"attempts/{attempt}").json()["status"] == "cancelled"
    attempt, state = start(client)
    assert client.delete("github/binding").is_success
    assert client.get("github/callback", params={"state": state, "code": "code"}).status_code == 400
    binding = login(client)
    grant = client.post("task-grants", json={"bindingId": binding, "browse": True}).json()["grant"]
    body = {"grant": grant, "tool": "github_list_repositories"}
    seen = []

    def repositories(token):
        seen.append(token)
        if token == "access":
            raise api.github.ProviderError("provider_auth", 409, "token expired")
        return ["team/course"]

    monkeypatch.setattr(api.github, "repositories", repositories)
    assert client.post("calls", json=body).json() == {"repositories": ["team/course"]}
    assert seen == ["access", "new-access"]
    monkeypatch.setattr(settings, "DESKTOP_GITHUB_DISABLED_TENANTS", "3")
    assert client.get("catalog").json()[0]["status"] == "unavailable"
    assert client.post("calls", json=body).status_code == 403

def test_disconnect_failure_keeps_binding_and_retry_cleans(connector, monkeypatch):
    client, engine = connector
    binding = login(client)
    with Session(engine) as db:
        original = db.get(DesktopConnectorBinding, binding)
        credential, version, account = original.credential, original.credential_version, original.account

    calls = []

    def fail_revoke(token):
        calls.append(token)
        raise api.github.ProviderError("provider_timeout", 504, "GitHub 请求超时，请重试")

    monkeypatch.setattr(api.github, "revoke", fail_revoke)
    failed = client.delete("github/binding")
    assert failed.status_code == 200
    assert failed.json()["upstreamRevoked"] is False
    assert failed.json()["status"] == "revoke_failed"
    assert calls == ["access"]
    with Session(engine) as db:
        row = db.get(DesktopConnectorBinding, binding)
        assert row.status == "revoke_failed"
        assert row.credential == credential
        assert row.credential_version == version
        assert row.account == account
        assert row.revoke_error
    catalog = client.get("catalog").json()[0]
    assert catalog["status"] == "revoke_failed"
    assert catalog["account"] == "teacher-gh"
    assert catalog["bound"] is False

    monkeypatch.setattr(api.github, "revoke", lambda token: calls.append(token))
    assert client.delete("github/binding").json() == {"upstreamRevoked": True}
    assert calls == ["access", "access"]
    with Session(engine) as db:
        row = db.get(DesktopConnectorBinding, binding)
        assert row.status == "disconnected"
        assert row.credential is None
        assert row.account == ""
        assert row.revoke_error is None


def test_disconnect_commits_revoking_before_upstream_and_cancels_attempt(connector, monkeypatch):
    client, engine = connector
    binding = login(client)
    attempt, _ = start(client)
    observed = []

    def revoke(token):
        with Session(engine) as db:
            row = db.get(DesktopConnectorBinding, binding)
            pending = db.get(DesktopConnectorAttempt, attempt)
            observed.append({
                "status": row.status,
                "credential": bool(row.credential),
                "account": row.account,
                "attemptId": row.attempt_id,
                "attemptStatus": pending.status,
                "verifier": pending.verifier,
            })
        return None

    monkeypatch.setattr(api.github, "revoke", revoke)
    assert client.delete("github/binding").json() == {"upstreamRevoked": True}
    assert observed == [{
        "status": "revoking", "credential": True, "account": "teacher-gh",
        "attemptId": None, "attemptStatus": "cancelled", "verifier": None,
    }]


def test_stale_disconnect_cannot_clear_newer_binding(connector, monkeypatch):
    client, engine = connector
    binding = login(client)
    newer = "11111111-1111-1111-1111-111111111111"

    def replace_binding(token):
        with Session(engine) as db:
            row = db.get(DesktopConnectorBinding, binding)
            row.id = newer
            row.status = "connected"
            row.credential_version += 1
            row.credential = api.pack({
                "access": "newer-access", "refresh": "newer-refresh",
                "expires": api.now() + 3600, "refresh_expires": api.now() + 7200,
            })
            db.commit()
        return None

    monkeypatch.setattr(api.github, "revoke", replace_binding)
    result = client.delete("github/binding").json()
    assert result["upstreamRevoked"] is True
    assert result["stale"] is True
    with Session(engine) as db:
        row = db.get(DesktopConnectorBinding, newer)
        assert row.status == "connected"
        assert row.credential is not None
        assert row.account == "teacher-gh"


def test_retry_after_remote_success_finishes_local_cleanup(connector, monkeypatch):
    client, engine = connector
    binding = login(client)
    with Session(engine) as db:
        row = db.get(DesktopConnectorBinding, binding)
        row.status = "revoking"
        row.revoke_requested_at = api.now() - 31
        db.commit()

    def already_revoked(token):
        raise api.github.AlreadyRevoked()

    monkeypatch.setattr(api.github, "revoke", already_revoked)
    assert client.delete("github/binding").json() == {"upstreamRevoked": True}
    with Session(engine) as db:
        row = db.get(DesktopConnectorBinding, binding)
        assert row.status == "disconnected"
        assert row.credential is None
        assert row.revoke_requested_at is None


def test_duplicate_disconnect_while_revoking_is_rejected(connector, monkeypatch):
    client, engine = connector
    binding = login(client)
    with Session(engine) as db:
        row = db.get(DesktopConnectorBinding, binding)
        row.status = "revoking"
        row.revoke_requested_at = api.now()
        db.commit()
    calls = []
    monkeypatch.setattr(api.github, "revoke", lambda token: calls.append(token))
    result = client.delete("github/binding").json()
    assert result["upstreamRevoked"] is False
    assert result["status"] == "revoking"
    assert calls == []
