"""学校只读连接器：CRUD、真实测试（打桩）、启停、角色开放、租户隔离。"""
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import connectors as connectors_router
from app.db.base_class import Base
from app.models.school_connector import SchoolConnectorRoleGrant
from app.models.tenant import Tenant, TenantMember
from app.models.user import User
from app.services import connector_service, model_role_directory
from app.services.permission_service import PermissionContext

TENANT_A = 1
TENANT_B = 2

ROLES = [
    model_role_directory.DirectoryRole(ref="r-jiaoyan", name="教研组"),
    model_role_directory.DirectoryRole(ref="r-xiaowu", name="校务组"),
]


def _seed(db) -> None:
    db.add(Tenant(id=TENANT_A, name="甲学校"))
    db.add(Tenant(id=TENANT_B, name="乙学校"))
    for uid, username, tenant_id in (
        (1, "owner_a", TENANT_A),
        (2, "member_a", TENANT_A),
        (3, "admin_b", TENANT_B),
    ):
        db.add(User(id=uid, username=username, hashed_password="x", tenant_id=tenant_id))
    db.add(TenantMember(tenant_id=TENANT_A, user_id=1, role="owner"))
    db.add(TenantMember(tenant_id=TENANT_A, user_id=2, role="member"))
    db.add(TenantMember(tenant_id=TENANT_B, user_id=3, role="admin"))
    db.commit()


def _ctx(user_id: int, tenant_id: int, role: str) -> PermissionContext:
    return PermissionContext(
        user_id=user_id, tenant_id=tenant_id, org_scopes=frozenset(), tenant_role=role
    )


def _api_env():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        _seed(db)

    ctxs = {
        1: _ctx(1, TENANT_A, "owner"),
        2: _ctx(2, TENANT_A, "member"),
        3: _ctx(3, TENANT_B, "admin"),
    }
    state = {"user_id": 1}

    def override_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        return SimpleNamespace(
            id=state["user_id"], is_active=True, tenant_id=None, username="x"
        )

    def override_ctx():
        return ctxs[state["user_id"]]

    app = FastAPI()
    app.include_router(connectors_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state, session_factory=SessionFactory)


@pytest.fixture()
def directory(monkeypatch):
    roles = list(ROLES)
    monkeypatch.setattr(model_role_directory, "list_roles", lambda tenant_id: roles)
    return roles


def _create(env, name="教学接口", url="https://example.com/api") -> dict:
    res = env.client.post("/connectors", json={"name": name, "url": url})
    assert res.status_code == 201, res.text
    return res.json()


class TestCrud:
    def test_create_list_detail_update(self, directory):
        env = _api_env()
        created = _create(env)
        assert created["name"] == "教学接口"
        assert created["type"] == "readonly"
        assert created["enabled"] is True
        assert created["has_credential"] is False
        assert created["last_test_success"] is None

        rows = env.client.get("/connectors").json()
        assert [row["id"] for row in rows] == [created["id"]]
        assert env.client.get("/connectors?q=教学").json()[0]["id"] == created["id"]
        assert env.client.get("/connectors?q=不存在").json() == []

        res = env.client.put(
            f"/connectors/{created['id']}",
            json={
                "name": "教学接口2",
                "url": "https://example.com/v2",
                "credential": "secret-token",
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["name"] == "教学接口2"
        assert body["has_credential"] is True
        assert "credential" not in body

        # 留空凭据 = 保留已保存
        res = env.client.put(
            f"/connectors/{created['id']}",
            json={"name": "教学接口2", "url": "https://example.com/v2"},
        )
        assert res.json()["has_credential"] is True

    def test_duplicate_name_rejected(self, directory):
        env = _api_env()
        _create(env)
        res = env.client.post(
            "/connectors", json={"name": "教学接口", "url": "https://example.com/x"}
        )
        assert res.status_code == 400

    def test_invalid_url_rejected_on_save(self, directory):
        env = _api_env()
        res = env.client.post("/connectors", json={"name": "a", "url": "not-a-url"})
        assert res.status_code == 400

    def test_member_forbidden(self, directory):
        env = _api_env()
        env.state["user_id"] = 2
        assert env.client.get("/connectors").status_code == 403

    def test_tenant_isolated(self, directory):
        env = _api_env()
        created = _create(env)
        env.state["user_id"] = 3
        assert env.client.get("/connectors").json() == []
        assert env.client.get(f"/connectors/{created['id']}").status_code == 404
        assert env.client.put(
            f"/connectors/{created['id']}",
            json={"name": "x", "url": "https://example.com/x"},
        ).status_code == 404


class TestProbe:
    @staticmethod
    def _stub_client(monkeypatch, *, status_code=200, error=None):
        class FakeResponse:
            def __init__(self):
                self.status_code = status_code

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, headers=None):
                if error is not None:
                    raise error
                return FakeResponse()

        monkeypatch.setattr(connector_service.httpx, "Client", FakeClient)
        monkeypatch.setattr(connector_service, "_assert_public_url", lambda url: None)

    def test_success_records_result(self, directory, monkeypatch):
        env = _api_env()
        created = _create(env)
        self._stub_client(monkeypatch, status_code=200)
        res = env.client.post(f"/connectors/{created['id']}/test")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["success"] is True
        assert body["http_status"] == 200
        row = env.client.get(f"/connectors/{created['id']}").json()
        assert row["last_test_success"] is True
        assert row["last_test_message"] == "HTTP 200"

    def test_failure_records_result(self, directory, monkeypatch):
        env = _api_env()
        created = _create(env)
        self._stub_client(monkeypatch, error=httpx.ConnectError("boom"))
        body = env.client.post(f"/connectors/{created['id']}/test").json()
        assert body["success"] is False
        assert "请求失败" in body["message"]
        row = env.client.get(f"/connectors/{created['id']}").json()
        assert row["last_test_success"] is False

    def test_private_address_rejected(self, directory):
        env = _api_env()
        created = _create(env)
        with pytest.raises(connector_service.ConnectorValidationError):
            connector_service._assert_public_url("http://127.0.0.1:8000/health")


class TestStatusAndRoles:
    def test_toggle_status(self, directory):
        env = _api_env()
        created = _create(env)
        res = env.client.put(
            f"/connectors/{created['id']}/status", json={"enabled": False}
        )
        assert res.status_code == 200
        assert res.json()["enabled"] is False

    def test_role_grant_revoke_roundtrip(self, directory):
        env = _api_env()
        created = _create(env)
        cid = created["id"]

        res = env.client.post(
            f"/connectors/{cid}/role-grants", json={"role_ref": "r-jiaoyan"}
        )
        assert res.status_code == 200, res.text
        rows = env.client.get(f"/connectors/{cid}/role-grants").json()
        by_ref = {row["ref"]: row for row in rows}
        assert by_ref["r-jiaoyan"]["granted"] is True

        # 列表的开放角色来自已授权记录
        assert env.client.get("/connectors").json()[0]["roles"] == ["教研组"]

        assert env.client.delete(
            f"/connectors/{cid}/role-grants?role_ref=r-jiaoyan"
        ).status_code == 204
        # 撤回保留记录：仍显示为未授权
        rows = env.client.get(f"/connectors/{cid}/role-grants").json()
        by_ref = {row["ref"]: row for row in rows}
        assert by_ref["r-jiaoyan"]["granted"] is False
        assert env.client.get("/connectors").json()[0]["roles"] == []

    def test_role_not_in_directory_rejected(self, directory):
        env = _api_env()
        created = _create(env)
        res = env.client.post(
            f"/connectors/{created['id']}/role-grants", json={"role_ref": "ghost"}
        )
        assert res.status_code == 400

    def test_granted_role_missing_from_directory(self, directory):
        env = _api_env()
        created = _create(env)
        env.client.post(
            f"/connectors/{created['id']}/role-grants", json={"role_ref": "r-jiaoyan"}
        )
        directory.clear()
        rows = env.client.get(f"/connectors/{created['id']}/role-grants").json()
        by_ref = {row["ref"]: row for row in rows}
        assert by_ref["r-jiaoyan"]["missing"] is True
        assert by_ref["r-jiaoyan"]["name"] == "教研组"
