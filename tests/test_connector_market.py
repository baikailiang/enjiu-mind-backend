from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
import threading
import zipfile
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import get_current_active_user, get_permission_context, require_org_admin
from app.api.v1.endpoints import connector_market
from app.core.secret_box import decrypt_secret
from app.db.base_class import Base
from app.db.session import get_db
from app.models.connector_market import (
    ConnectorMarketInstall,
    ConnectorMarketItem,
    ConnectorMarketVersion,
    ConnectorOAuthAttempt,
    ConnectorOAuthBinding,
)
from app.models.user import User
from app.services import connector_oauth_service as oauth
from app.services.connector_market_service import MAX_FILES, MAX_FILE, MAX_PACKAGE
from app.services.connector_oauth_service import ATTEMPT_TOKEN_WINDOW
from app.services.permission_service import PermissionContext
from app.services.storage.local import LocalStorage


# ── 模拟 OAuth 提供方 ───────────────────────────────────────────────────────


class OAuthHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):  # noqa: N802 - http.server 约定
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8")
        form = {key: values[0] for key, values in parse_qs(raw).items()}
        state = self.server.state
        if self.path.startswith("/token"):
            state["token_requests"].append(form)
            mode = state["token_mode"]
            if mode == "json-error":
                self._send(400, {"error": "invalid_grant", "error_description": "expired"})
                return
            if mode == "not-json":
                self._send_raw(200, b"<html>not json</html>", "text/html")
                return
            if mode == "redirect":
                self._send_raw(302, b"", "text/plain", extra={"Location": "/elsewhere"})
                return
            if form.get("grant_type") == "refresh_token":
                self._send(200, state["refresh_response"])
            else:
                self._send(200, state["token_response"])
            return
        if self.path.startswith("/revoke"):
            state["revoke_requests"].append(form)
            if state["revoke_status"] == 200:
                self._send(200, {})
            else:
                self._send(state["revoke_status"], {"error": "server_error"})
            return
        self._send(404, {"error": "not_found"})

    def _send(self, status_code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_raw(status_code, body, "application/json")

    def _send_raw(self, status_code: int, body: bytes, content_type: str, extra=None) -> None:
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: A003 - 静默测试日志
        pass


@pytest.fixture
def oauth_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), OAuthHandler)
    server.daemon_threads = True
    server.state = {
        "token_requests": [],
        "revoke_requests": [],
        "token_mode": "ok",
        "revoke_status": 200,
        "token_response": {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "scope": "read write",
            "account": "demo-user",
        },
        "refresh_response": {
            "access_token": "access-2",
            "refresh_token": "refresh-2",
            "expires_in": 1800,
            "scope": "read write",
        },
    }
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    yield base, server.state
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


# ── 连接器包构造 ────────────────────────────────────────────────────────────


def oauth_auth(base: str, **overrides) -> dict:
    config = {
        "type": "oauth",
        "authorizeUrl": "https://provider.example.com/oauth/authorize",
        "tokenUrl": base.rstrip("/") + "/token",
        "clientId": "public-client-id",
        "scopes": ["read", "write"],
        "header": "Authorization",
        "valueTemplate": "Bearer ${access_token}",
        "revokeUrl": base.rstrip("/") + "/revoke",
    }
    config.update(overrides)
    return config


def default_mcp(**overrides) -> dict:
    server = {"type": "streamable-http", "url": "https://example.com/mcp"}
    server.update(overrides)
    return {"mcpServers": {"demo": server}}


def plugin_manifest(slug: str = "demo-connector", version: str = "1.0.0", auth=None) -> dict:
    return {
        "name": slug,
        "version": version,
        "description": "演示连接器，读取协作空间的消息。",
        "extensions": {
            "ai.enjiu": {
                "displayName": "Demo Connector",
                "category": "协作",
                "tags": ["协作", "消息"],
                "auth": auth if auth is not None else {"type": "none"},
            }
        },
    }


def symlink_entry(name: str) -> tuple[zipfile.ZipInfo, bytes]:
    info = zipfile.ZipInfo(name)
    info.external_attr = 0o120777 << 16
    return info, b"../../outside"


def make_package(
    slug: str = "demo-connector",
    version: str = "1.0.0",
    *,
    auth=None,
    mcp: dict | None = None,
    plugin: dict | None = None,
    plugin_text: str | None = None,
    omit_plugin: bool = False,
    omit_mcp: bool = False,
    extra_files: dict[str, bytes] | None = None,
    extra_entries: list[tuple[zipfile.ZipInfo, bytes]] | None = None,
) -> bytes:
    files: dict[str, str] = {}
    if not omit_plugin:
        files["plugin.json"] = (
            plugin_text
            if plugin_text is not None
            else json.dumps(plugin if plugin is not None else plugin_manifest(slug, version, auth),
                            ensure_ascii=False)
        )
    if not omit_mcp:
        files["mcp.json"] = json.dumps(mcp if mcp is not None else default_mcp(), ensure_ascii=False)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content.encode("utf-8"))
        for name, content in (extra_files or {}).items():
            archive.writestr(name, content)
        for info, content in extra_entries or []:
            archive.writestr(info, content)
    return buffer.getvalue()


# ── 应用 fixture ────────────────────────────────────────────────────────────


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'connector-market.sqlite'}")
    Base.metadata.create_all(engine, tables=[
        User.__table__,
        ConnectorMarketItem.__table__,
        ConnectorMarketVersion.__table__,
        ConnectorMarketInstall.__table__,
        ConnectorOAuthBinding.__table__,
        ConnectorOAuthAttempt.__table__,
    ])
    session = sessionmaker(bind=engine)
    with session() as db:
        db.add_all([
            User(id=1, username="admin", tenant_id=1, hashed_password="unused"),
            User(id=2, username="member", tenant_id=1, hashed_password="unused"),
            User(id=3, username="other", tenant_id=2, hashed_password="unused"),
            User(id=4, username="root", tenant_id=1, is_superuser=True, hashed_password="unused"),
        ])
        db.commit()

    storage = LocalStorage(tmp_path / "storage")
    monkeypatch.setattr("app.services.connector_market_service.get_storage", lambda: storage)
    monkeypatch.setenv(
        "CONNECTOR_OAUTH_CLIENTS",
        json.dumps({"demo-connector": {"clientSecret": "server-secret"}}),
    )
    monkeypatch.setenv(
        "CONNECTOR_OAUTH_CALLBACK_URL",
        "https://app.example.test/api/v1/connector-market/oauth/callback",
    )

    def database():
        with session() as db:
            yield db

    def context(request: Request):
        return PermissionContext(
            user_id=int(request.headers.get("x-test-user", "1")),
            tenant_id=int(request.headers.get("x-test-tenant", "1")),
            is_superuser=request.headers.get("x-test-superuser") == "1",
            tenant_role="admin",
        )

    def admin(request: Request):
        return context(request)

    app = FastAPI()
    app.include_router(connector_market.router)
    app.include_router(connector_market.callback_router)
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_permission_context] = context
    app.dependency_overrides[get_current_active_user] = lambda: User(id=1, hashed_password="unused")
    app.dependency_overrides[require_org_admin] = admin
    with TestClient(app, base_url="http://test/connector-market/") as client:
        yield client, session
    engine.dispose()


def publish(client, data: bytes | None = None, *, headers: dict | None = None,
            superuser: bool = False, **form):
    merged = dict(headers or {})
    if superuser:
        merged.setdefault("x-test-superuser", "1")
    return client.post(
        "publish",
        data=form,
        headers=merged,
        files={"package": ("connector.zip", data or make_package(), "application/zip")},
    )


def report(client, slug: str = "demo-connector", *, version: str = "1.0.0",
           device_id: str = "dev-1", uninstall: bool = False, headers: dict | None = None):
    return client.post(
        f"items/{slug}/install-report",
        json={"version": version, "device_id": device_id, "uninstall": uninstall},
        headers=headers or {},
    )


def start(client, slug: str = "demo-connector", headers: dict | None = None):
    response = client.post("oauth/start", json={"slug": slug}, headers=headers or {})
    assert response.status_code == 200, response.text
    body = response.json()
    params = parse_qs(urlsplit(body["url"]).query)
    return body["id"], params


def login(client, slug: str = "demo-connector"):
    attempt_id, params = start(client, slug)
    response = client.get(
        "oauth/callback", params={"state": params["state"][0], "code": "auth-code"}
    )
    assert response.status_code == 200, response.text
    return attempt_id, params["state"][0]


# ── 目录 / 发布 / 下载 ─────────────────────────────────────────────────────


def test_github_package_uses_standard_market(fixture, tmp_path):
    client, _ = fixture
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_github_connector.py"
    output = tmp_path / "github.zip"
    subprocess.run([sys.executable, str(script), str(output)], check=True)
    data = output.read_bytes()
    created = publish(client, data)
    assert created.status_code == 201, created.text
    assert client.get("", params={"q": "GitHub"}).json()["items"][0]["slug"] == "github"
    detail = client.get("items/github").json()
    assert detail["versions"][0]["auth"]["type"] == "api-key"
    assert detail["versions"][0]["mcp_url"] == "https://api.githubcopilot.com/mcp/x/repos/readonly"
    downloaded = client.get("bundles/github/download", params={"version": "1.0.0"})
    assert downloaded.content == data
    with zipfile.ZipFile(io.BytesIO(downloaded.content)) as package:
        plugin = json.loads(package.read("plugin.json"))["extensions"]["ai.enjiu"]
        assert plugin["scheduledReadOnly"] is True
        assert plugin["allowedTools"] == ["search_repositories", "get_file_contents"]
    assert oauth._tokens({"access_token": "fixture"}, fallback_scopes=[])["expires_at"] is None


def test_publish_list_detail_download_and_config(fixture):
    client, _ = fixture
    payload = make_package(auth={
        "type": "oauth",
        "authorizeUrl": "https://provider.example.com/oauth/authorize",
        "tokenUrl": "https://provider.example.com/oauth/token",
        "clientId": "public-client-id",
        "scopes": ["read"],
        "header": "Authorization",
        "valueTemplate": "Bearer ${access_token}",
    })
    response = publish(client, payload, changelog="首个版本", category="协作", publisher_name="平台组")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True
    assert body["repeated"] is False
    item = body["item"]
    assert item["slug"] == "demo-connector"
    assert item["display_name"] == "Demo Connector"
    assert item["visibility"] == "tenant"
    assert item["status"] == "published"
    assert item["latest_version"] == "1.0.0"
    assert item["category"] == "协作"
    assert item["tags"] == ["协作", "消息"]
    assert item["publisher_name"] == "平台组"

    version = body["version"]
    assert version["semver"] == "1.0.0"
    assert version["mcp_url"] == "https://example.com/mcp"
    assert version["sha256"] == hashlib.sha256(payload).hexdigest()
    assert version["fingerprint"]
    assert version["size"] == len(payload)
    assert version["file_count"] == 2
    assert version["auth"]["type"] == "oauth"
    assert version["auth"]["client_id"] == "public-client-id"
    assert version["auth"]["scopes"] == ["read"]
    assert "client_secret" not in json.dumps(version)

    listed = client.get("", params={"q": "协作"}).json()
    assert listed["total"] == 1
    assert listed["items"][0]["slug"] == "demo-connector"
    assert client.get("", params={"category": "协作"}).json()["total"] == 1
    assert client.get("", params={"sort": "name"}).json()["total"] == 1
    assert client.get("", params={"sort": "installs"}).json()["total"] == 1

    detail = client.get("items/demo-connector").json()
    assert [row["semver"] for row in detail["versions"]] == ["1.0.0"]
    assert detail["versions"][0]["mcp_url"] == "https://example.com/mcp"
    assert detail["versions"][0]["auth"]["token_url"] == "https://provider.example.com/oauth/token"
    assert detail["versions"][0]["changelog"] == "首个版本"

    download = client.get("bundles/demo-connector/download", params={"version": "1.0.0"})
    assert download.status_code == 200
    assert download.content == payload
    assert download.headers["content-type"].startswith("application/zip")
    assert client.get("bundles/demo-connector/download").content == payload
    assert client.get("bundles/demo-connector/download", params={"version": "9.9.9"}).status_code == 404

    config = client.get("config").json()
    assert config == {
        "catalog": {"max_description": 200, "max_total": 12000},
        "disabled": [],
        "approval_rules": {},
    }


def test_duplicate_version_and_new_version(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201

    repeated = publish(client)
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["repeated"] is True
    assert repeated.json()["created"] is False

    changed = publish(client, make_package(extra_files={"notes.txt": b"different"}))
    assert changed.status_code == 409, changed.text

    newer = publish(client, make_package(version="1.1.0"))
    assert newer.status_code == 201, newer.text
    assert newer.json()["item"]["latest_version"] == "1.1.0"
    detail = client.get("items/demo-connector").json()
    assert [row["semver"] for row in detail["versions"]] == ["1.1.0", "1.0.0"]
    assert client.get("bundles/demo-connector/download").status_code == 200


def test_publish_accepts_explicit_slug_and_version(fixture):
    client, _ = fixture
    plugin = plugin_manifest("演示连接器", "1.0.0")
    package = make_package(plugin=plugin)
    assert publish(client, package).status_code == 400

    created = publish(client, package, slug="quote-check", version="1.0.0", display_name="报价核对")
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["item"]["slug"] == "quote-check"
    assert body["item"]["display_name"] == "报价核对"
    assert body["version"]["semver"] == "1.0.0"

    assert publish(client, package, slug="Bad Slug", version="1.0.0").status_code == 400
    assert publish(client, package, slug="quote-check", version="1").status_code == 400


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"omit_plugin": True}, id="missing-plugin"),
        pytest.param({"omit_mcp": True}, id="missing-mcp"),
        pytest.param({"plugin_text": "{not json"}, id="plugin-bad-json"),
        pytest.param({"plugin_text": "[]"}, id="plugin-not-object"),
        pytest.param({"mcp": {"mcpServers": {}}}, id="mcp-empty"),
        pytest.param(
            {"mcp": {"mcpServers": {"demo": {"url": "http://example.com/mcp"}}}},
            id="mcp-http",
        ),
        pytest.param(
            {"mcp": {"mcpServers": {"demo": {"url": "https://user:pass@example.com/mcp"}}}},
            id="mcp-userinfo",
        ),
        pytest.param(
            {"mcp": {"mcpServers": {"demo": {"url": "https://example.com/mcp?x=1"}}}},
            id="mcp-query",
        ),
        pytest.param(
            {"mcp": {"mcpServers": {"demo": {"url": "https://example.com/mcp#frag"}}}},
            id="mcp-fragment",
        ),
        pytest.param({"extra_files": {"../evil.json": b"x"}}, id="traversal"),
        pytest.param({"extra_files": {"/etc/passwd": b"x"}}, id="absolute"),
        pytest.param({"extra_files": {"C:/evil.json": b"x"}}, id="drive"),
        pytest.param({"extra_entries": [symlink_entry("resources/link")]}, id="symlink"),
        pytest.param(
            {"extra_files": {f"assets/r{i}.txt": b"x" for i in range(MAX_FILES)}},
            id="too-many-files",
        ),
        pytest.param(
            {"extra_files": {"assets/big.bin": b"0" * (MAX_FILE + 1)}},
            id="file-too-large",
        ),
        pytest.param(
            {"auth": {"type": "saml"}},
            id="bad-auth-type",
        ),
        pytest.param(
            {"auth": {"type": "oauth", "authorizeUrl": "https://a.example.com/auth",
                      "tokenUrl": "https://a.example.com/token", "clientId": "x",
                      "clientSecret": "leaked"}},
            id="client-secret-in-package",
        ),
        pytest.param(
            {"auth": {"type": "oauth", "authorizeUrl": "https://a.example.com/auth",
                      "clientId": "x"}},
            id="oauth-missing-token-url",
        ),
        pytest.param(
            {"auth": {"type": "oauth", "authorizeUrl": "https://a.example.com/auth",
                      "tokenUrl": "https://a.example.com/token", "clientId": "x",
                      "valueTemplate": "Bearer ${token}"}},
            id="bad-value-template",
        ),
    ],
)
def test_rejects_unsafe_or_invalid_packages(fixture, kwargs):
    client, _ = fixture
    response = publish(client, make_package(**kwargs))
    assert response.status_code == 400, response.text


def test_rejects_bad_zip_and_oversized_upload(fixture, monkeypatch):
    client, _ = fixture
    assert publish(client, b"not-a-zip").status_code == 400

    monkeypatch.setattr(connector_market, "MAX_PACKAGE", 128)
    oversized = publish(client, b"0" * 129)
    assert oversized.status_code == 413, oversized.text

    from app.services import connector_market_service as svc
    from app.services.connector_market_service import ConnectorMarketError

    with pytest.raises(ConnectorMarketError) as excinfo:
        svc._parse_package(b"0" * (MAX_PACKAGE + 1))
    assert excinfo.value.status == 413


def test_tenant_isolation_and_public_visibility(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201
    other = {"x-test-user": "3", "x-test-tenant": "2"}
    assert client.get("", headers=other).json()["total"] == 0
    assert client.get("items/demo-connector", headers=other).status_code == 404
    assert client.get("bundles/demo-connector/download", headers=other).status_code == 404
    assert report(client, "demo-connector", headers=other).status_code == 404

    denied = publish(client, make_package(slug="public-connector"), visibility="public")
    assert denied.status_code == 403, denied.text
    allowed = publish(
        client, make_package(slug="public-connector"), visibility="public", superuser=True
    )
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["item"]["visibility"] == "public"
    assert client.get("items/public-connector", headers=other).status_code == 200
    assert client.get("bundles/public-connector/download", headers=other).status_code == 200
    assert [row["slug"] for row in client.get("", headers=other).json()["items"]] == [
        "public-connector"
    ]
    assert client.get("items/demo-connector", headers=other).status_code == 404


def test_install_report_counts_and_uninstall(fixture):
    client, _ = fixture
    assert publish(client).status_code == 201

    assert report(client).json() == {
        "slug": "demo-connector", "status": "installed", "version": "1.0.0"
    }
    assert client.get("items/demo-connector").json()["install_count"] == 1

    assert report(client, uninstall=True).json()["status"] == "uninstalled"
    assert report(client, uninstall=True).json()["status"] == "uninstalled"
    assert client.get("items/demo-connector").json()["install_count"] == 0

    assert report(client, device_id="dev-1").json()["status"] == "installed"
    assert report(client, device_id="dev-2").json()["status"] == "installed"
    assert client.get("items/demo-connector").json()["install_count"] == 2

    member = {"x-test-user": "2"}
    assert report(client, device_id="dev-2", headers=member).status_code == 200
    assert client.get("items/demo-connector", headers=member).json()["install_count"] == 3
    listed = client.get("", params={"sort": "installs"}).json()["items"]
    assert listed[0]["install_count"] == 3


# ── OAuth broker ───────────────────────────────────────────────────────────


def test_oauth_start_validates_auth_type_and_secret(fixture, oauth_server, monkeypatch):
    base, _state = oauth_server
    client, _ = fixture

    assert publish(client, make_package(slug="api-key-connector", auth={"type": "api-key"})).status_code == 201
    not_oauth = client.post("oauth/start", json={"slug": "api-key-connector"})
    assert not_oauth.status_code == 400, not_oauth.text

    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201

    monkeypatch.delenv("CONNECTOR_OAUTH_CLIENTS", raising=False)
    missing_secret = client.post("oauth/start", json={"slug": "demo-connector"})
    assert missing_secret.status_code == 400, missing_secret.text
    assert "client secret" in missing_secret.json()["detail"]

    monkeypatch.setenv(
        "CONNECTOR_OAUTH_CLIENTS",
        json.dumps({"demo-connector": {"clientSecret": "server-secret"}}),
    )
    attempt_id, params = start(client)
    assert attempt_id
    assert params["client_id"] == ["public-client-id"]
    assert params["redirect_uri"] == [
        "https://app.example.test/api/v1/connector-market/oauth/callback"
    ]
    assert params["code_challenge_method"] == ["S256"]
    assert params["scope"] == ["read write"]
    assert params["state"][0]

    assert client.post("oauth/start", json={"slug": "Bad Slug"}).status_code == 400
    assert client.post("oauth/start", json={"slug": "missing-connector"}).status_code == 404

    # 再次发起会作废旧 pending 事务（state 单次性）
    second_id, second = start(client)
    assert second_id != attempt_id
    first_callback = client.get(
        "oauth/callback", params={"state": params["state"][0], "code": "code"}
    )
    assert first_callback.status_code == 400


def test_oauth_callback_attempt_and_encrypted_storage(fixture, oauth_server):
    base, state = oauth_server
    client, session = fixture
    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201

    attempt_id, params = start(client)
    response = client.get(
        "oauth/callback", params={"state": params["state"][0], "code": "auth-code"}
    )
    assert response.status_code == 200, response.text
    assert "已连接" in response.text

    status = client.get(f"oauth/attempts/{attempt_id}").json()
    assert status["status"] == "completed"
    assert status["access_token"] == "access-1"
    assert status["account"] == "demo-user"
    assert status["scopes"] == ["read", "write"]
    assert status["expires_at"]
    assert status["error"] == ""

    # 同一用户在窗口内可重复读取
    assert client.get(f"oauth/attempts/{attempt_id}").json()["access_token"] == "access-1"

    # state 单次使用：重复回调直接 400
    assert client.get(
        "oauth/callback", params={"state": params["state"][0], "code": "auth-code"}
    ).status_code == 400

    # 其他用户 / 其他租户看不到该事务
    assert client.get(
        f"oauth/attempts/{attempt_id}", headers={"x-test-user": "2"}
    ).status_code == 404
    assert client.get(
        f"oauth/attempts/{attempt_id}", headers={"x-test-user": "3", "x-test-tenant": "2"}
    ).status_code == 404

    with session() as db:
        attempt = db.get(ConnectorOAuthAttempt, attempt_id)
        assert attempt.status == "completed"
        assert attempt.verifier_enc is None
        assert attempt.access_token_enc and "access-1" not in attempt.access_token_enc
        assert decrypt_secret(attempt.access_token_enc) == "access-1"

        binding = db.scalars(select(ConnectorOAuthBinding)).one()
        assert (binding.tenant_id, binding.user_id, binding.slug) == (1, 1, "demo-connector")
        assert binding.status == "connected"
        assert binding.access_token_enc and "access-1" not in binding.access_token_enc
        assert binding.refresh_token_enc and "refresh-1" not in binding.refresh_token_enc
        assert decrypt_secret(binding.refresh_token_enc) == "refresh-1"

    assert state["token_requests"][0]["client_secret"] == "server-secret"
    assert state["token_requests"][0]["code_verifier"]


def test_oauth_attempt_expires_after_ttl(fixture, oauth_server, monkeypatch):
    base, _state = oauth_server
    client, _ = fixture
    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201
    attempt_id, params = start(client)

    real_now = oauth._now
    monkeypatch.setattr(oauth, "_now", lambda: real_now() + timedelta(minutes=6))
    expired = client.get(
        "oauth/callback", params={"state": params["state"][0], "code": "auth-code"}
    )
    assert expired.status_code == 400
    assert client.get(f"oauth/attempts/{attempt_id}").json()["status"] == "expired"


def test_oauth_callback_handles_provider_errors_and_cancel(fixture, oauth_server):
    base, state = oauth_server
    client, _ = fixture
    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201

    # 用户拒绝授权：cancelled
    attempt_id, params = start(client)
    denied = client.get(
        "oauth/callback",
        params={"state": params["state"][0], "error": "access_denied"},
    )
    assert denied.status_code == 200
    assert client.get(f"oauth/attempts/{attempt_id}").json()["status"] == "cancelled"

    # 上游返回非 JSON：failed，并带明确的错误信息
    state["token_mode"] = "not-json"
    attempt_id, params = start(client)
    broken = client.get(
        "oauth/callback", params={"state": params["state"][0], "code": "auth-code"}
    )
    assert broken.status_code == 400
    body = client.get(f"oauth/attempts/{attempt_id}").json()
    assert body["status"] == "failed"
    assert "无法解析" in body["error"]
    assert body["access_token"] is None

    # 上游要求重定向：拒绝跟随
    state["token_mode"] = "redirect"
    attempt_id, params = start(client)
    redirected = client.get(
        "oauth/callback", params={"state": params["state"][0], "code": "auth-code"}
    )
    assert redirected.status_code == 400
    body = client.get(f"oauth/attempts/{attempt_id}").json()
    assert body["status"] == "failed"
    assert "重定向" in body["error"]

    # 未配置的回调 state 一律拒绝
    assert client.get("oauth/callback", params={"state": "unknown"}).status_code == 400


def test_oauth_refresh_and_revoke(fixture, oauth_server):
    base, state = oauth_server
    client, session = fixture
    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201
    login(client)

    refreshed = client.post("oauth/refresh", json={"slug": "demo-connector"})
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["access_token"] == "access-2"
    assert body["expires_at"]
    assert body["scopes"] == ["read", "write"]
    assert state["token_requests"][-1]["grant_type"] == "refresh_token"
    assert state["token_requests"][-1]["refresh_token"] == "refresh-1"

    with session() as db:
        binding = db.scalars(select(ConnectorOAuthBinding)).one()
        assert decrypt_secret(binding.access_token_enc) == "access-2"
        assert decrypt_secret(binding.refresh_token_enc) == "refresh-2"

    revoked = client.post("oauth/revoke", json={"slug": "demo-connector"})
    assert revoked.status_code == 200, revoked.text
    assert revoked.json() == {"revoked": True, "upstream_revoked": True, "error": ""}
    assert state["revoke_requests"][-1]["token"] == "access-2"

    with session() as db:
        assert db.scalars(select(ConnectorOAuthBinding)).first() is None

    assert client.post("oauth/refresh", json={"slug": "demo-connector"}).status_code == 404
    assert client.post("oauth/revoke", json={"slug": "demo-connector"}).json() == {
        "revoked": True, "upstream_revoked": True, "error": ""
    }

    # 其他用户没有绑定，互不影响
    assert client.post(
        "oauth/refresh", json={"slug": "demo-connector"}, headers={"x-test-user": "2"}
    ).status_code == 404


def test_oauth_revoke_failure_still_clears_local_binding(fixture, oauth_server):
    base, state = oauth_server
    client, session = fixture
    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201
    login(client)

    state["revoke_status"] = 500
    revoked = client.post("oauth/revoke", json={"slug": "demo-connector"})
    assert revoked.status_code == 200, revoked.text
    body = revoked.json()
    assert body["revoked"] is True
    assert body["upstream_revoked"] is False
    assert "server_error" in body["error"]

    with session() as db:
        assert db.scalars(select(ConnectorOAuthBinding)).first() is None


def test_oauth_refresh_invalid_grant_requires_reauth(fixture, oauth_server):
    base, state = oauth_server
    client, session = fixture
    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201
    login(client)

    state["token_mode"] = "json-error"
    response = client.post("oauth/refresh", json={"slug": "demo-connector"})
    assert response.status_code == 409, response.text
    assert "重新授权" in response.json()["detail"]

    with session() as db:
        binding = db.scalars(select(ConnectorOAuthBinding)).one()
        assert binding.status == "reauthorize"
        assert binding.access_token_enc is None
        assert binding.refresh_token_enc is None
        assert binding.expires_at is None

    # 本地已无可用 token，再次刷新只能要求重新授权
    assert client.post("oauth/refresh", json={"slug": "demo-connector"}).status_code == 404


def test_oauth_attempt_token_window_closes(fixture, oauth_server, monkeypatch):
    base, _state = oauth_server
    client, _ = fixture
    assert publish(client, make_package(auth=oauth_auth(base))).status_code == 201
    attempt_id, _ = login(client)

    assert client.get(f"oauth/attempts/{attempt_id}").json()["access_token"] == "access-1"

    real_now = oauth._now
    monkeypatch.setattr(
        oauth, "_now", lambda: real_now() + ATTEMPT_TOKEN_WINDOW + timedelta(seconds=1)
    )
    body = client.get(f"oauth/attempts/{attempt_id}").json()
    assert body["status"] == "completed"
    assert body["access_token"] is None
    assert body["expires_at"] is None
