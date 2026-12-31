"""管理审计：写入、筛选、详情、权限与租户隔离。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import org as org_router
from app.api.v1.endpoints import school_audit, users as users_router
from app.db.base_class import Base
from app.models.school_audit import SchoolAuditLog
from app.models.tenant import OrgUnit, Permission, Role, Tenant, TenantMember
from app.models.user import User
from app.services import school_audit_service as audit


@pytest.fixture
def env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    import app.models.base as _mb  # noqa: F401

    Base.metadata.create_all(bind=engine)
    with Session() as db:
        db.add_all(
            [
                Tenant(id=1, name="青禾学院", is_default=True),
                Tenant(id=2, name="另一所学校", is_default=False),
                User(id=1, username="admin", hashed_password="x", is_active=True, tenant_id=1),
                User(id=2, username="member", hashed_password="x", is_active=True, tenant_id=1),
                User(id=3, username="other_admin", hashed_password="x", is_active=True, tenant_id=2),
                TenantMember(tenant_id=1, user_id=1, role="owner"),
                TenantMember(tenant_id=1, user_id=2, role="member"),
                TenantMember(tenant_id=2, user_id=3, role="owner"),
                OrgUnit(id=1, tenant_id=1, unit_type="college", name="青禾学院"),
                OrgUnit(id=2, tenant_id=2, unit_type="college", name="别家学院"),
                Permission(code="kb.view", resource="kb", action="view"),
                Role(
                    id=10,
                    tenant_id=2,
                    code="other_role",
                    name="别家角色",
                    description="",
                    is_builtin=False,
                    scope="kb",
                ),
            ]
        )
        db.commit()

    app = FastAPI()
    app.include_router(org_router.router)
    app.include_router(users_router.router)
    app.include_router(school_audit.router)

    state = SimpleNamespace(user_id=1)

    def override_db():
        with Session() as db:
            yield db

    def override_user():
        with Session() as db:
            return db.get(User, state.user_id)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            session=Session,
            login=lambda user_id: setattr(state, "user_id", user_id),
        )
    engine.dispose()


def _record(env, **kwargs):
    with env.session() as db:
        defaults = dict(
            tenant_id=1,
            actor_id=1,
            category=audit.CATEGORY_ROLE_PERMISSION,
            action="创建角色",
            target_type="role",
            target_id="1",
            target_name="资料管理员",
        )
        defaults.update(kwargs)
        audit.record(db, **defaults)


def test_audit_writes_for_org_and_user_mutations(env):
    client = env.client

    created = client.post(
        "/org/roles",
        json={"code": "kb_helper", "name": "资料协助员", "description": "", "scope": "kb", "permissions": ["kb.view"]},
    )
    assert created.status_code == 201, created.text
    created_unit = client.post("/org/units", json={"unit_type": "department", "name": "教务处", "parent_id": 1})
    assert created_unit.status_code == 201, created_unit.text
    created_user = client.post(
        "/users", json={"username": "new_member", "password": "secret123", "is_active": True}
    )
    assert created_user.status_code == 201, created_user.text

    listing = client.get("/audit/school-logs")
    assert listing.status_code == 200, listing.text
    data = listing.json()
    assert data["total"] == 3
    actions = [item["action"] for item in data["items"]]
    assert actions == ["创建成员", "创建组织", "创建角色"]
    assert {item["category"] for item in data["items"]} == {
        "role_permission",
        "resource_config",
    }
    assert all(item["actor_name"] == "admin" for item in data["items"])
    assert data["actors"] == [{"id": 1, "name": "admin"}]

    filtered = client.get("/audit/school-logs", params={"category": "resource_config"})
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 1
    assert filtered.json()["items"][0]["action"] == "创建组织"


def test_audit_filters_pagination_and_sanitization(env):
    _record(env, category=audit.CATEGORY_ROLE_PERMISSION, action="创建角色", target_name="角色A")
    _record(env, category=audit.CATEGORY_RESOURCE_CONFIG, action="创建模型", target_name="模型A")
    _record(
        env,
        actor_id=2,
        actor_name="member",
        category=audit.CATEGORY_OPEN_SCOPE,
        action="开放给角色",
        target_name="教学制度库",
        related_name="教研组",
        detail={"role": "教研组", "api_key": "should-not-leak", "password": "p@ss"},
    )
    client = env.client

    page = client.get("/audit/school-logs", params={"page": 1, "page_size": 2})
    assert page.status_code == 200
    body = page.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    assert body["actors"] == [{"id": 1, "name": "admin"}, {"id": 2, "name": "member"}]

    by_actor = client.get("/audit/school-logs", params={"actor_id": 2})
    assert by_actor.json()["total"] == 1
    item = by_actor.json()["items"][0]
    assert item["category_label"] == "开放范围"
    assert item["related_name"] == "教研组"
    assert "detail" not in item
    assert client.get(f"/audit/school-logs/{item['id']}").status_code == 404

    with env.session() as db:
        row = db.query(SchoolAuditLog).filter_by(target_name="教学制度库").one()
        assert '"api_key": "已隐藏"' in row.detail_json
        assert '"password": "已隐藏"' in row.detail_json
        assert "p@ss" not in row.detail_json
        assert "should-not-leak" not in row.detail_json

    today = item["created_at"][:10]
    by_date = client.get(
        "/audit/school-logs", params={"start_date": today, "end_date": today}
    )
    assert by_date.json()["total"] == 3
    bad_date = client.get("/audit/school-logs", params={"start_date": "2026/01/01"})
    assert bad_date.status_code == 400
    bad_category = client.get("/audit/school-logs", params={"category": "unknown"})
    assert bad_category.status_code == 400


def test_audit_permission_and_tenant_isolation(env):
    _record(env, action="本校事件", target_name="本校对象")
    with env.session() as db:
        audit.record(
            db,
            tenant_id=2,
            actor_id=3,
            category=audit.CATEGORY_RESOURCE_CONFIG,
            action="外校事件",
            target_name="外校对象",
        )
        other = db.query(SchoolAuditLog).filter_by(tenant_id=2).first()
        other_id = other.id

    client = env.client
    own = client.get("/audit/school-logs").json()
    assert own["total"] == 1
    assert own["items"][0]["target_name"] == "本校对象"

    assert client.get(f"/audit/school-logs/{other_id}").status_code == 404

    cross_query = client.get("/audit/school-logs", params={"tenant_id": 2})
    assert cross_query.status_code == 403
    assert "外校事件" not in cross_query.text


def test_non_admin_cannot_query_audit(env):
    _record(env, action="本校事件")
    env.login(2)
    denied = env.client.get("/audit/school-logs")
    assert denied.status_code == 403
    assert "本校事件" not in denied.text
