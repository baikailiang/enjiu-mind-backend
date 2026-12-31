import base64
import hashlib

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import auth, desktop_auth
from app.core.security import create_access_token
from app.db.session import get_db
from app.models.desktop_session import DesktopSession
from app.models.user import User


def test_desktop_approval_exchanges_once_with_pkce_and_revocation(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    User.__table__.create(engine)
    DesktopSession.__table__.create(engine)
    with Session(engine) as db:
        db.add(User(id=1, username="desktop-tester", hashed_password="unused", tenant_id=2, is_active=True))
        db.commit()

    def db_override():
        with Session(engine) as db:
            yield db

    monkeypatch.setattr(desktop_auth, "_identity", lambda _, user, expires: {
        "user_id": user.id, "username": user.username, "tenant_id": user.tenant_id, "expires_at": expires,
    })
    app = FastAPI()
    app.include_router(desktop_auth.router)
    app.include_router(auth.router)
    app.dependency_overrides[get_db] = db_override
    browser = {"Authorization": "Bearer " + create_access_token(1)}
    state = "s" * 43
    verifier = "v" * 43
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    with TestClient(app) as client:
        request = client.post("/desktop-auth/start", json={"state": state, "code_challenge": challenge}).json()["request"]
        assert client.get("/auth/me", headers={"Authorization": "Bearer " + request}).status_code == 401
        assert client.post("/desktop-auth/authorize", json={"request": request}).status_code == 401
        approval = client.post("/desktop-auth/authorize", headers=browser, json={"request": request})
        assert approval.status_code == 200
        assert approval.headers["Cache-Control"] == "no-store"
        assert set(approval.json()) == {"code", "state"}
        assert client.post("/desktop-auth/authorize", headers=browser, json={"request": request}).status_code == 409
        payload = {"request": request, **approval.json(), "code_verifier": verifier}
        assert client.post("/desktop-auth/exchange", json={**payload, "code_verifier": "w" * 43}).status_code == 400
        assert client.post("/desktop-auth/exchange", json={**payload, "state": "t" * 43}).status_code == 400
        token = client.post("/desktop-auth/exchange", json=payload).json()["access_token"]
        desktop = {"Authorization": "Bearer " + token}
        assert client.post("/desktop-auth/exchange", json=payload).status_code == 400
        assert client.get("/desktop-auth/session", headers=desktop).json()["tenant_id"] == 2
        assert client.get("/auth/me", headers=desktop).status_code == 200
        assert client.get("/desktop-auth/session", headers=browser).status_code == 401
        assert client.post("/desktop-auth/logout", headers=desktop).status_code == 204
        assert client.get("/auth/me", headers=desktop).status_code == 401
        assert client.get("/auth/me", headers=browser).status_code == 200
        adopted = client.post("/desktop-auth/adopt", headers=browser)
        assert adopted.status_code == 200
        migrated = {"Authorization": "Bearer " + adopted.json()["access_token"]}
        assert client.get("/desktop-auth/session", headers=migrated).status_code == 200
        assert client.post("/desktop-auth/adopt", headers=migrated).status_code == 400
    engine.dispose()


def test_desktop_health_and_signed_config_snapshot(tmp_path, monkeypatch):
    config = {
        "payload": {
            "format": "steplume-school-config-1",
            "schoolName": "测试学校",
            "tenantCode": "tenant-test",
            "serviceBaseUrl": "https://school.example.edu.cn",
            "updateUrl": "https://school.example.edu.cn/steplume/updates",
            "updateChannel": "tenant-test",
            "configVersion": 3,
            "issuedAt": "2026-12-16T10:00:00Z",
        },
        "signature": {"alg": "Ed25519", "keyId": "school-config-2026-01", "value": "sig"},
    }
    path = tmp_path / "school-config.json"
    path.write_text(__import__("json").dumps(config), encoding="utf-8")
    app = FastAPI()
    app.include_router(desktop_auth.router)
    with TestClient(app) as client:
        monkeypatch.delenv("DESKTOP_SCHOOL_CONFIG_PATH", raising=False)
        health = client.get("/desktop-auth/health")
        assert health.status_code == 200
        assert health.json() == {"ok": True, "desktopLoginEnabled": True}
        assert client.get("/desktop-auth/config").status_code == 404
        monkeypatch.setenv("DESKTOP_SCHOOL_CONFIG_PATH", str(path))
        health = client.get("/desktop-auth/health")
        assert health.status_code == 200
        assert health.json()["configVersion"] == 3
        snapshot = client.get("/desktop-auth/config")
        assert snapshot.status_code == 200
        assert snapshot.json() == config
        assert snapshot.headers["Cache-Control"] == "no-store"
