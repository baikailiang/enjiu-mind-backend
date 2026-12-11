"""学校技能管理：导入新版本、重复版本拒绝、版本切换、启停、角色开放。"""
import io
import zipfile
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import skills_admin as skills_router
from app.db.base_class import Base
from app.models.school_skill import SchoolSkillRoleGrant, SchoolSkillVersion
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
        display_name="大纲结构校验", description="", version="2", status="enabled",
    ))
    db.add(SchoolSkillVersion(
        tenant_id=TENANT_A, skill_pack_id=11, version="v2", file_count=3, is_active=True,
    ))
    db.add(SchoolSkillVersion(
        tenant_id=TENANT_A, skill_pack_id=11, version="v1", file_count=2, is_active=False,
    ))
    db.add(SchoolSkillRoleGrant(
        tenant_id=TENANT_A, skill_pack_id=11, role_ref="jiaoyanzu",
        role_name="教研组", granted=True,
    ))
    db.add(SchoolSkillRoleGrant(
        tenant_id=TENANT_A, skill_pack_id=11, role_ref="xiaowuzu",
        role_name="校务组", granted=False,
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
    app.include_router(skills_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state, session_factory=SessionFactory)


@pytest.fixture()
def directory(monkeypatch):
    monkeypatch.setattr(model_role_directory, "list_roles", lambda tenant_id: list(ROLES))


def _zip_bytes(name: str, description: str = "demo", version: str = "") -> bytes:
    meta = f"---\nname: {name}\ndescription: {description}\n"
    if version:
        meta += f"metadata:\n  version: \"{version}\"\n"
    meta += "---\n\n按步骤完成任务。\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", meta)
        zf.writestr("scripts/run.py", "print('hi')\n")
    return buf.getvalue()


def _import(env, data: bytes, filename="skill.zip"):
    return env.client.post(
        "/skills-admin/import",
        files={"file": (filename, data, "application/zip")},
    )


class TestListAndVersions:
    def test_list_with_roles_and_version(self, directory):
        env = _api_env()
        rows = env.client.get("/skills-admin").json()
        assert len(rows) == 1
        row = rows[0]
        assert row["name"] == "大纲结构校验"
        assert row["version"] == "v2"
        assert row["enabled"] is True
        assert row["import_label"] == "导入成功"
        assert row["roles"] == ["教研组"]

    def test_filter_by_status(self, directory):
        env = _api_env()
        assert env.client.get("/skills-admin?status=enabled").json()[0]["id"] == 11
        assert env.client.get("/skills-admin?status=disabled").json() == []

    def test_versions_and_activate(self, directory):
        env = _api_env()
        versions = env.client.get("/skills-admin/11/versions").json()
        by_version = {row["version"]: row for row in versions}
        assert by_version["v2"]["is_active"] is True
        assert by_version["v1"]["is_active"] is False
        assert by_version["v2"]["file_count"] == 3

        res = env.client.post(
            f"/skills-admin/11/versions/{by_version['v1']['id']}/activate"
        )
        assert res.status_code == 200, res.text
        assert res.json()["version"] == "v1"
        versions = env.client.get("/skills-admin/11/versions").json()
        assert {row["version"]: row["is_active"] for row in versions} == {
            "v2": False,
            "v1": True,
        }

    def test_detail(self, directory):
        env = _api_env()
        row = env.client.get("/skills-admin/11").json()
        assert row["file_count"] >= 0
        assert row["roles"] == ["教研组"]

    def test_member_forbidden(self, directory):
        env = _api_env()
        env.state["user_id"] = 2
        assert env.client.get("/skills-admin").status_code == 403

    def test_tenant_isolated(self, directory):
        env = _api_env()
        env.state["user_id"] = 3
        assert env.client.get("/skills-admin").json() == []
        assert env.client.get("/skills-admin/11").status_code == 404


class TestImport:
    def test_import_new_pack(self, directory):
        env = _api_env()
        res = _import(env, _zip_bytes("new-skill"))
        assert res.status_code == 201, res.text
        body = res.json()
        assert body["name"] == "new-skill"
        assert body["version"] == "1"
        assert body["enabled"] is True
        versions = env.client.get(
            f"/skills-admin/{body['id']}/versions"
        ).json()
        assert len(versions) == 1
        assert versions[0]["is_active"] is True

    def test_duplicate_version_rejected(self, directory):
        env = _api_env()
        data = _zip_bytes("new-skill", version="2")
        assert _import(env, data).status_code == 201
        res = _import(env, data)
        assert res.status_code == 400
        assert "已存在" in res.json()["detail"]

    def test_import_next_version_and_switch(self, directory):
        env = _api_env()
        first = _import(env, _zip_bytes("multi", version="1")).json()
        second = _import(env, _zip_bytes("multi", version="2"))
        assert second.status_code == 201, second.text
        second_body = second.json()
        assert second_body["id"] == first["id"]
        assert second_body["version"] == "2"

        versions = env.client.get(
            f"/skills-admin/{first['id']}/versions"
        ).json()
        assert {row["version"]: row["is_active"] for row in versions} == {
            "2": True,
            "1": False,
        }

    def test_import_requires_admin(self, directory):
        env = _api_env()
        env.state["user_id"] = 2
        assert _import(env, _zip_bytes("x")).status_code == 403


class TestStatusAndRoles:
    def test_toggle_and_grants(self, directory):
        env = _api_env()
        res = env.client.put("/skills-admin/11/status", json={"enabled": False})
        assert res.status_code == 200
        assert res.json()["enabled"] is False

        res = env.client.post(
            "/skills-admin/11/role-grants", json={"role_ref": "r-xiaowu"}
        )
        assert res.status_code == 200, res.text
        rows = env.client.get("/skills-admin/11/role-grants").json()
        by_ref = {row["ref"]: row for row in rows}
        assert by_ref["r-xiaowu"]["granted"] is True
        assert env.client.get("/skills-admin").json()[0]["roles"] == ["教研组", "校务组"]

        assert env.client.delete(
            "/skills-admin/11/role-grants?role_ref=r-jiaoyan"
        ).status_code == 204
        rows = env.client.get("/skills-admin/11/role-grants").json()
        by_ref = {row["ref"]: row for row in rows}
        assert by_ref["r-jiaoyan"]["granted"] is False

    def test_role_not_in_directory(self, directory):
        env = _api_env()
        res = env.client.post(
            "/skills-admin/11/role-grants", json={"role_ref": "ghost"}
        )
        assert res.status_code == 400
