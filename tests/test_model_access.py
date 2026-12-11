"""模型模块：企业模型授权、学校启停、接入测试、默认规则。

覆盖的既定决策：

1. 企业模型 = 平台模型（tenant_id=0），由外部平台同步、学校端只读；
2. 学校只看到已授权给本校的企业模型，并自己管理「本校启用」；
3. 学校侧不能测试企业模型；
4. 模型角色功能已移除（无 role-grants / model.authorize）。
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
from app.models.ai_model_access import ModelTenantAccess, ModelTestResult
from app.models.tenant import Tenant, TenantMember
from app.models.user import User
from app.services import ai_model_service, model_test_service
from app.services.permission_service import PermissionContext

TENANT_A = 1
TENANT_B = 2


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

    # 甲学校的自有模型：向量（默认）+ 大模型（非默认）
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
    # 平台模型：10 已（历史/手工）标成默认但没有任何学校授权；11 非默认
    db.add(AiModel(
        id=10, name="企业大模型", model_type=MODEL_TYPE_LLM, deploy_type="cloud",
        vendor="qwen", model_name="qwen3.8-max-plus",
        api_base="https://platform.example/v1", api_key="sk-platform",
        is_default=True, enabled=True, remark="",
        tenant_id=PLATFORM_TENANT_ID, owner_id=1,
    ))
    db.add(AiModel(
        id=11, name="企业备用大模型", model_type=MODEL_TYPE_LLM, deploy_type="cloud",
        vendor="qwen", model_name="qwen3.8-max-lite",
        api_base="https://platform-2.example/v1", api_key="sk-platform-2",
        is_default=False, enabled=True, remark="",
        tenant_id=PLATFORM_TENANT_ID, owner_id=1,
    ))
    db.commit()


def _ctx(user_id: int, tenant_id: int, role: str) -> PermissionContext:
    return PermissionContext(
        user_id=user_id, tenant_id=tenant_id, org_scopes=frozenset(), tenant_role=role
    )


OWNER_A = _ctx(1, TENANT_A, "owner")
ADMIN_A = _ctx(2, TENANT_A, "admin")
MEMBER_A = _ctx(3, TENANT_A, "member")
ADMIN_B = _ctx(4, TENANT_B, "admin")


def _api_env():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        _seed(db)

    ctxs = {1: OWNER_A, 2: ADMIN_A, 3: MEMBER_A, 4: ADMIN_B}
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


def _grant(db, model_id: int, tenant_id: int, school_enabled: bool = True) -> None:
    db.add(ModelTenantAccess(
        tenant_id=tenant_id, model_id=model_id, status="authorized",
        school_enabled=school_enabled, remark="", granted_by=1,
    ))
    db.commit()


class TestVisibility:
    def test_platform_hidden_until_authorized(self):
        env = _api_env()
        env.state["user_id"] = 2
        rows = {m["id"] for m in env.client.get("/models").json()["items"]}
        assert 10 not in rows and 11 not in rows

    def test_authorized_platform_visible_and_usable(self):
        env = _api_env()
        with env.session_factory() as db:
            _grant(db, 10, TENANT_A)
        env.state["user_id"] = 2
        rows = {m["id"]: m for m in env.client.get("/models").json()["items"]}
        assert rows[10]["authorization_status"] == "authorized"
        assert rows[10]["school_enabled"] is True
        assert rows[10]["effective_enabled"] is True

    def test_own_models_are_local_source(self):
        env = _api_env()
        env.state["user_id"] = 2
        own = env.client.get("/models?authorization=own").json()["items"]
        assert {m["id"] for m in own} == {1, 2}
        assert {m["source"] for m in own} == {"local"}


class TestSchoolStatus:
    def test_tenant_model_toggle(self):
        env = _api_env()
        env.state["user_id"] = 2
        res = env.client.put("/models/1/school-status", json={"enabled": False})
        assert res.status_code == 400  # 默认模型先切换
        res = env.client.put("/models/2/school-status", json={"enabled": False})
        assert res.status_code == 200, res.text
        assert res.json()["enabled"] is False
        assert res.json()["effective_enabled"] is False
        assert env.client.put("/models/2/school-status", json={"enabled": True}).status_code == 200

    def test_platform_model_school_side_toggle(self):
        """企业模型由学校自己启停：只改本校准入，不动平台全局启用。"""
        env = _api_env()
        with env.session_factory() as db:
            _grant(db, 10, TENANT_A)
        env.state["user_id"] = 2
        res = env.client.put("/models/10/school-status", json={"enabled": False})
        assert res.status_code == 200, res.text
        assert res.json()["school_enabled"] is False
        assert res.json()["effective_enabled"] is False
        with env.session_factory() as db:
            assert db.get(AiModel, 10).enabled is True
        res = env.client.put("/models/10/school-status", json={"enabled": True})
        assert res.status_code == 200 and res.json()["effective_enabled"] is True


class TestDetailAndDelete:
    def test_platform_detail_has_tenant_count(self):
        env = _api_env()
        with env.session_factory() as db:
            _grant(db, 10, TENANT_A)
            _grant(db, 10, TENANT_B)
        env.state["user_id"] = 2
        body = env.client.get("/models/10").json()
        assert body["authorized_tenant_count"] == 2
        assert "role_grants" not in body

    def test_platform_with_active_authorization_cannot_be_deleted(self):
        env = _api_env()
        with env.session_factory() as db:
            _grant(db, 11, TENANT_A)
        env.state["user_id"] = 2
        assert env.client.delete("/models/11").status_code == 403


class TestModelTest:
    def test_tenant_model_test_and_records(self, monkeypatch):
        env = _api_env()
        monkeypatch.setattr(
            model_test_service,
            "run_test",
            lambda record: model_test_service.TestOutcome(True, 200, 12, ""),
        )
        env.state["user_id"] = 2
        res = env.client.post("/models/2/test")
        assert res.status_code == 200, res.text
        assert res.json()["success"] is True
        records = env.client.get("/models/2/test-records").json()
        assert len(records) == 1
        # 列表带出最近一次测试结果（本地模型的接入状态列用）
        items = {m["id"]: m for m in env.client.get("/models").json()["items"]}
        assert items[2]["last_test_success"] is True

    def test_platform_model_cannot_be_tested(self):
        env = _api_env()
        with env.session_factory() as db:
            _grant(db, 10, TENANT_A)
        env.state["user_id"] = 2
        assert env.client.post("/models/10/test").status_code == 403

    def test_member_has_no_test_permission(self):
        env = _api_env()
        env.state["user_id"] = 3
        assert env.client.post("/models/2/test").status_code == 403


def test_model_module_has_no_permission_codes():
    """模型管理权限码已下线：模型模块按学校管理员身份放行。"""
    from app.services import permission_service

    assert not hasattr(permission_service, "MODEL_PERMISSIONS")
    assert not hasattr(permission_service, "model_permissions_for")
    assert permission_service.is_school_admin(OWNER_A) is True
    assert permission_service.is_school_admin(MEMBER_A) is False
