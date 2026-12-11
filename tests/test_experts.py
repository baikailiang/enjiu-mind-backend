"""学校专家：列表/新增/保存/启停/引用校验/角色开放/租户隔离。"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import experts as experts_router
from app.db.base_class import Base
from app.models.knowledge import KnowledgeBase
from app.models.skill_pack import SkillPack
from app.models.tenant import Tenant, TenantMember
from app.models.user import User
from app.services import model_role_directory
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
    db.add(SkillPack(
        id=11, tenant_id=TENANT_A, name="outline-check",
        display_name="大纲结构校验", status="enabled",
    ))
    db.add(SkillPack(
        id=12, tenant_id=TENANT_B, name="other-skill",
        display_name="别校技能", status="enabled",
    ))
    db.add(KnowledgeBase(
        id=21, tenant_id=TENANT_A, name="教学制度库", description="",
        visibility="PUBLIC_TENANT", doc_count=2, is_deleted=False,
    ))
    db.add(KnowledgeBase(
        id=22, tenant_id=TENANT_B, name="别校知识库", description="",
        visibility="PUBLIC_TENANT", doc_count=0, is_deleted=False,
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
    app.include_router(experts_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state, session_factory=SessionFactory)


@pytest.fixture()
def directory(monkeypatch):
    monkeypatch.setattr(model_role_directory, "list_roles", lambda tenant_id: list(ROLES))


def _create(env, name="教学大纲审校") -> dict:
    res = env.client.post("/experts", json={"name": name})
    assert res.status_code == 201, res.text
    return res.json()


def _default_update(**extra) -> dict:
    payload = {
        "name": "教学大纲审校",
        "description": "按本校教学制度审校大纲结构与要点，给出修改建议。",
        "instructions": "审校大纲结构，指出缺项与修改建议。",
        "skill_pack_id": 11,
        "knowledge_base_id": 21,
        "update_refs": True,
    }
    payload.update(extra)
    return payload


class TestCrud:
    def test_create_list_and_configure(self, directory):
        env = _api_env()
        created = _create(env)
        assert created["source"] == "local"
        assert created["enabled"] is True
        assert created["reference_count"] == 0
        assert created["skill"] is None

        rows = env.client.get("/experts").json()
        assert [row["id"] for row in rows] == [created["id"]]
        assert env.client.get("/experts?q=大纲").json()[0]["id"] == created["id"]
        assert env.client.get("/experts?q=不存在").json() == []

        res = env.client.put(f"/experts/{created['id']}", json=_default_update())
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["description"].startswith("按本校教学制度")
        assert body["reference_count"] == 2
        assert body["skill"]["name"] == "大纲结构校验"
        assert body["skill"]["enabled"] is True
        assert body["knowledge_base"]["name"] == "教学制度库"
        assert body["knowledge_base"]["visibility_label"] == "公开可见"

    def test_duplicate_name_rejected(self, directory):
        env = _api_env()
        _create(env)
        res = env.client.post("/experts", json={"name": "教学大纲审校"})
        assert res.status_code == 400

    def test_instructions_required(self, directory):
        env = _api_env()
        created = _create(env)
        res = env.client.put(
            f"/experts/{created['id']}",
            json={"instructions": "   "},
        )
        assert res.status_code == 400
        assert "指令不能为空" in res.json()["detail"]

    def test_reference_must_be_visible(self, directory):
        env = _api_env()
        created = _create(env)
        res = env.client.put(
            f"/experts/{created['id']}", json=_default_update(skill_pack_id=12)
        )
        assert res.status_code == 400

        res = env.client.put(
            f"/experts/{created['id']}", json=_default_update(knowledge_base_id=22)
        )
        assert res.status_code == 400

    def test_reference_options_only_own_tenant(self, directory):
        env = _api_env()
        skills = env.client.get("/experts/references/skills").json()
        assert [item["id"] for item in skills] == [11]
        kbs = env.client.get("/experts/references/knowledge").json()
        assert [item["id"] for item in kbs] == [21]

    def test_reference_options_mark_referenced(self, directory):
        env = _api_env()
        created = _create(env)
        env.client.put(f"/experts/{created['id']}", json=_default_update())
        skills = env.client.get(
            f"/experts/references/skills?expert_id={created['id']}"
        ).json()
        assert skills[0]["referenced"] is True
        assert skills[0]["version"]
        assert skills[0]["import_label"] == "导入成功"
        kbs = env.client.get(
            f"/experts/references/knowledge?expert_id={created['id']}"
        ).json()
        assert kbs[0]["referenced"] is True
        assert kbs[0]["doc_count"] == 2
        assert kbs[0]["org_label"] == "全校"

    def test_member_forbidden(self, directory):
        env = _api_env()
        env.state["user_id"] = 2
        assert env.client.get("/experts").status_code == 403

    def test_tenant_isolated(self, directory):
        env = _api_env()
        created = _create(env)
        env.state["user_id"] = 3
        assert env.client.get("/experts").json() == []
        assert env.client.get(f"/experts/{created['id']}").status_code == 404
        assert env.client.put(
            f"/experts/{created['id']}", json=_default_update()
        ).status_code == 404


class TestStatusAndRoles:
    def test_toggle_and_roles(self, directory):
        env = _api_env()
        created = _create(env)
        eid = created["id"]

        res = env.client.put(f"/experts/{eid}/status", json={"enabled": False})
        assert res.status_code == 200
        assert res.json()["enabled"] is False

        res = env.client.post(
            f"/experts/{eid}/role-grants", json={"role_ref": "r-jiaoyan"}
        )
        assert res.status_code == 200, res.text
        assert env.client.get("/experts").json()[0]["roles"] == ["教研组"]

        assert env.client.delete(
            f"/experts/{eid}/role-grants?role_ref=r-jiaoyan"
        ).status_code == 204
        rows = env.client.get(f"/experts/{eid}/role-grants").json()
        by_ref = {row["ref"]: row for row in rows}
        assert by_ref["r-jiaoyan"]["granted"] is False
        assert env.client.get("/experts").json()[0]["roles"] == []

    def test_role_not_in_directory_rejected(self, directory):
        env = _api_env()
        created = _create(env)
        res = env.client.post(
            f"/experts/{created['id']}/role-grants", json={"role_ref": "ghost"}
        )
        assert res.status_code == 400
