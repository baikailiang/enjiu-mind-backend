"""模型 × 角色 使用授权（独立功能切片）。

只验证本功能自己的行为：授权 / 撤回 / 幂等 / 目录外角色 / 跨租户 /
企业授权失效 / 模型删除清理。不涉及运行时模型解析。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import models as models_router
from app.db.base_class import Base
from app.models.ai_model import (
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    PLATFORM_TENANT_ID,
    AiModel,
)
from app.models.ai_model_access import ModelTenantAccess
from app.models.model_role_grant import ModelRoleGrant
from app.models.tenant import Tenant, TenantMember
from app.models.user import User
from app.services import model_role_directory
from app.services.permission_service import PermissionContext

TENANT_A = 1
TENANT_B = 2

ROLES = [
    model_role_directory.DirectoryRole(ref="r-jiaoyan", name="教研组"),
    model_role_directory.DirectoryRole(ref="r-xiaowu", name="校务组"),
    # 目录重复 ref：只保留第一条
    model_role_directory.DirectoryRole(ref="r-jiaoyan", name="教研组(重复)"),
]


def _seed(db) -> None:
    db.add(Tenant(id=TENANT_A, name="甲学校"))
    db.add(Tenant(id=TENANT_B, name="乙学校"))
    for uid, username, tenant_id in (
        (1, "owner_a", TENANT_A),
        (2, "admin_a", TENANT_A),
        (3, "member_a", TENANT_A),
        (4, "admin_b", TENANT_B),
    ):
        db.add(User(id=uid, username=username, hashed_password="x", tenant_id=tenant_id))
    db.add(TenantMember(tenant_id=TENANT_A, user_id=1, role="owner"))
    db.add(TenantMember(tenant_id=TENANT_A, user_id=2, role="admin"))
    db.add(TenantMember(tenant_id=TENANT_A, user_id=3, role="member"))
    db.add(TenantMember(tenant_id=TENANT_B, user_id=4, role="admin"))
    db.add(AiModel(
        id=1, name="甲向量", model_type=MODEL_TYPE_EMBEDDING, deploy_type="local",
        vendor="", model_name="bge-m3",
        api_base="https://tenant-a.example/v1", api_key="",
        dimension=1024, is_default=True, enabled=True, remark="",
        tenant_id=TENANT_A, owner_id=2,
    ))
    db.add(AiModel(
        id=2, name="甲大模型", model_type=MODEL_TYPE_LLM, deploy_type="cloud",
        vendor="qwen", model_name="qwen3.8-max",
        api_base="https://tenant-a.example/v1", api_key="sk-a-llm",
        is_default=False, enabled=True, remark="",
        tenant_id=TENANT_A, owner_id=2,
    ))
    db.add(AiModel(
        id=10, name="企业大模型", model_type=MODEL_TYPE_LLM, deploy_type="cloud",
        vendor="qwen", model_name="qwen3.8-max-plus",
        api_base="https://platform.example/v1", api_key="sk-platform",
        is_default=False, enabled=True, remark="",
        tenant_id=PLATFORM_TENANT_ID, owner_id=1,
    ))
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
        2: _ctx(2, TENANT_A, "admin"),
        3: _ctx(3, TENANT_A, "member"),
        4: _ctx(4, TENANT_B, "admin"),
    }
    state: dict = {"user_id": 2}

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
    app.include_router(models_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state, session_factory=SessionFactory)


@pytest.fixture()
def directory(monkeypatch):
    """默认给一份角色目录；用 mutable 列表方便测「目录里角色消失」。"""
    roles = list(ROLES)
    monkeypatch.setattr(model_role_directory, "list_roles", lambda tenant_id: roles)
    return roles


def _grant_platform(db, model_id: int, status: str = "authorized") -> None:
    db.add(ModelTenantAccess(
        tenant_id=TENANT_A, model_id=model_id, status=status,
        school_enabled=True, remark="", granted_by=1,
    ))
    db.commit()


class TestGrantMatrix:
    def test_directory_lists_roles_all_ungranted(self, directory):
        env = _api_env()
        res = env.client.get("/models/2/role-grants")
        assert res.status_code == 200, res.text
        assert res.json() == [
            {"ref": "r-jiaoyan", "name": "教研组", "granted": False, "missing": False},
            {"ref": "r-xiaowu", "name": "校务组", "granted": False, "missing": False},
        ]

    def test_grant_then_revoke_roundtrip(self, directory):
        env = _api_env()
        res = env.client.post("/models/2/role-grants", json={"role_ref": "r-jiaoyan"})
        assert res.status_code == 200, res.text
        assert res.json()["granted"] is True

        rows = env.client.get("/models/2/role-grants").json()
        assert {r["ref"]: r["granted"] for r in rows}["r-jiaoyan"] is True

        res = env.client.delete("/models/2/role-grants?role_ref=r-jiaoyan")
        assert res.status_code == 204
        rows = env.client.get("/models/2/role-grants").json()
        # 撤回保留记录：角色仍在列表里，只是变成未授权
        by_ref = {r["ref"]: r for r in rows}
        assert by_ref["r-jiaoyan"]["granted"] is False
        assert by_ref["r-jiaoyan"]["name"] == "教研组"

        # 重复撤回仍然 204
        assert env.client.delete(
            "/models/2/role-grants?role_ref=r-jiaoyan"
        ).status_code == 204

    def test_duplicate_grant_is_idempotent_and_refreshes_name(self, directory):
        env = _api_env()
        assert env.client.post(
            "/models/2/role-grants", json={"role_ref": "r-jiaoyan"}
        ).status_code == 200
        directory.clear()
        directory.append(model_role_directory.DirectoryRole(ref="r-jiaoyan", name="教研中心"))
        assert env.client.post(
            "/models/2/role-grants", json={"role_ref": "r-jiaoyan"}
        ).status_code == 200
        rows = env.client.get("/models/2/role-grants").json()
        assert rows[0]["name"] == "教研中心"

    def test_role_not_in_directory_rejected(self, directory):
        env = _api_env()
        res = env.client.post("/models/2/role-grants", json={"role_ref": "ghost"})
        assert res.status_code == 400

    def test_granted_role_missing_from_directory_still_visible(self, directory):
        env = _api_env()
        env.client.post("/models/2/role-grants", json={"role_ref": "r-jiaoyan"})
        directory.clear()
        directory.append(model_role_directory.DirectoryRole(ref="r-xiaowu", name="校务组"))
        rows = env.client.get("/models/2/role-grants").json()
        by_ref = {r["ref"]: r for r in rows}
        assert by_ref["r-jiaoyan"]["missing"] is True
        assert by_ref["r-jiaoyan"]["name"] == "教研组"
        assert by_ref["r-jiaoyan"]["granted"] is True
        # 目录外的角色仍可撤回；撤回后记录保留、显示未授权
        assert env.client.delete(
            "/models/2/role-grants?role_ref=r-jiaoyan"
        ).status_code == 204
        rows = env.client.get("/models/2/role-grants").json()
        by_ref = {r["ref"]: r for r in rows}
        assert by_ref["r-jiaoyan"]["granted"] is False
        assert by_ref["r-jiaoyan"]["missing"] is True


class TestAccessBoundaries:
    def test_member_forbidden(self, directory):
        env = _api_env()
        env.state["user_id"] = 3
        assert env.client.get("/models/2/role-grants").status_code == 403
        assert env.client.post(
            "/models/2/role-grants", json={"role_ref": "r-jiaoyan"}
        ).status_code == 403

    def test_other_tenant_model_not_found(self, directory):
        env = _api_env()
        env.state["user_id"] = 4
        assert env.client.get("/models/2/role-grants").status_code == 404
        assert env.client.post(
            "/models/2/role-grants", json={"role_ref": "r-jiaoyan"}
        ).status_code == 404
        assert env.client.delete(
            "/models/2/role-grants?role_ref=r-jiaoyan"
        ).status_code == 404

    def test_platform_model_without_authorization_not_found(self, directory):
        env = _api_env()
        assert env.client.get("/models/10/role-grants").status_code == 404

    def test_enterprise_valid_can_grant(self, directory):
        env = _api_env()
        with env.session_factory() as db:
            _grant_platform(db, 10, "authorized")
        assert env.client.post(
            "/models/10/role-grants", json={"role_ref": "r-jiaoyan"}
        ).status_code == 200

    def test_enterprise_revoked_model_not_visible_and_grants_preserved(self, directory):
        env = _api_env()
        with env.session_factory() as db:
            _grant_platform(db, 10, "authorized")
        env.client.post("/models/10/role-grants", json={"role_ref": "r-jiaoyan"})
        with env.session_factory() as db:
            db.query(ModelTenantAccess).filter(
                ModelTenantAccess.model_id == 10
            ).update({"status": "revoked"})
            db.commit()
        # 企业授权失效后模型对学校不可见：读写都 404
        assert env.client.get("/models/10/role-grants").status_code == 404
        assert env.client.post(
            "/models/10/role-grants", json={"role_ref": "r-xiaowu"}
        ).status_code == 404
        assert env.client.delete(
            "/models/10/role-grants?role_ref=r-jiaoyan"
        ).status_code == 404
        # 已保存的授权行保留，企业授权恢复后仍可看到
        with env.session_factory() as db:
            rows = db.scalars(
                select(ModelRoleGrant).where(ModelRoleGrant.model_id == 10)
            ).all()
            assert [r.role_ref for r in rows] == ["r-jiaoyan"]


class TestCleanup:
    def test_delete_model_removes_grants(self, directory):
        env = _api_env()
        env.client.post("/models/2/role-grants", json={"role_ref": "r-jiaoyan"})
        assert env.client.delete("/models/2").status_code == 204
        with env.session_factory() as db:
            assert db.scalars(
                select(ModelRoleGrant).where(ModelRoleGrant.model_id == 2)
            ).all() == []
