"""组织管理员（owner/admin）权限边界的 API 级测试。

P1 权限下放的核心风险是**横向越权**：组织管理员必须只能看到、只能操作
**本组织且非超管**的目标。这里把边界逐条钉死：

- 成员列表按本组织过滤（看不到别家组织的人）；
- 建成员强制进本组织、不可设超管、不可造 owner；
- 改成员只能改本组织非超管目标，tenant_id / is_superuser 字段对其关闭；
- 组织架构 / 角色 / 审计对组织管理员开放（本就按 ctx.tenant_id 收口）；
- 组织列表（平台运营）仍仅超管可访问。

测试环境与 workflow/conftest 同一套做法：内存 SQLite + dependency_overrides。
"""
from types import SimpleNamespace
from threading import Lock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db
from app.api.v1.endpoints import org as org_router
from app.api.v1.endpoints import users as users_router
from app.db.base_class import Base
from app.models.user import User
from app.models.tenant import (
    OrgUnit,
    Permission,
    Role,
    RolePermission,
    Tenant,
    TenantMember,
)


class _AuthState:
    user: User | None = None


def _make_env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    import app.models.base as _mb  # noqa: F401

    Base.metadata.create_all(bind=engine)
    with Session() as db:
        db.add(Tenant(id=1, name="默认组织", is_default=True))
        db.add(Tenant(id=2, name="另一所学校", is_default=False))
        # id=1 平台超管；id=2 本组织管理员；id=3 本组织普通成员；
        # id=4 另一组织的成员（越权目标）；id=5 未加入成员表的本组织用户
        db.add(User(id=1, username="root", hashed_password="x", is_active=True, is_superuser=True, tenant_id=1))
        db.add(User(id=2, username="admin_li", hashed_password="x", is_active=True, tenant_id=1))
        db.add(User(id=3, username="member_wang", hashed_password="x", is_active=True, tenant_id=1))
        db.add(User(id=4, username="other_org", hashed_password="x", is_active=True, tenant_id=2))
        db.add(User(id=5, username="orphan", hashed_password="x", is_active=True, tenant_id=1))
        db.add(TenantMember(tenant_id=1, user_id=1, role="owner"))
        db.add(TenantMember(tenant_id=1, user_id=2, role="admin"))
        db.add(TenantMember(tenant_id=1, user_id=3, role="member"))
        db.add(TenantMember(tenant_id=2, user_id=4, role="admin"))
        db.add(OrgUnit(id=1, tenant_id=1, unit_type="college", name="信息学院"))
        db.add(OrgUnit(id=2, tenant_id=2, unit_type="college", name="别家学院"))
        db.add(Role(id=1, code="owner", name="所有者", is_builtin=True))
        db.add(Permission(code="kb.read", resource="kb", action="read", description="读知识库"))
        db.commit()

    def override_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    state = _AuthState()

    def override_user():
        assert state.user is not None
        return state.user

    app = FastAPI()
    app.include_router(users_router.router)
    app.include_router(org_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    return SimpleNamespace(client=TestClient(app), session=Session, auth=state, lock=Lock())


@pytest.fixture
def env():
    e = _make_env()
    e.auth.user = None
    return e


def login(env, user_id: int):
    db = env.session()
    try:
        env.auth.user = db.get(User, user_id)
    finally:
        db.close()


# ── 成员列表：组织管理员只看本组织 ─────────────────────────────────────────


def test_org_admin_sees_only_own_tenant_members(env):
    login(env, 2)  # admin_li：组织1的管理员
    res = env.client.get("/api/v1/users" if False else "/users")
    assert res.status_code == 200
    names = {u["username"] for u in res.json()}
    # 本组织（含兜底进默认组织的孤儿）都在；别家组织的人绝不能出现
    assert {"root", "admin_li", "member_wang", "orphan"} <= names
    assert "other_org" not in names


def test_superuser_sees_all_users(env):
    login(env, 1)
    res = env.client.get("/users")
    assert res.status_code == 200
    assert "other_org" in {u["username"] for u in res.json()}


def test_plain_member_cannot_list_users(env):
    login(env, 3)  # member_wang：普通成员
    assert env.client.get("/users").status_code == 403


def test_user_without_membership_cannot_list_users(env):
    login(env, 5)  # orphan：有归属但不在成员表 → 按普通成员处理
    assert env.client.get("/users").status_code == 403


# ── 建成员：强制本组织 + 不可设超管/owner ──────────────────────────────────


def test_org_admin_creates_member_into_own_tenant(env):
    login(env, 2)
    res = env.client.post("/users", json={
        "username": "new_teacher", "password": "secret123",
        "tenant_id": 2,  # 恶意指定别家组织 → 必须被强制改回本组织
        "tenant_role": "member",
    })
    assert res.status_code == 201
    body = res.json()
    assert body["tenant_id"] == 1, "组织管理员建人必须强制进本组织"
    assert body["is_superuser"] is False
    # 成员表同步落了（选人下拉能看到他）
    db = env.session()
    row = db.query(TenantMember).filter_by(user_id=body["id"]).one()
    assert row.tenant_id == 1 and row.role == "member"


def test_org_admin_cannot_create_superuser_or_owner(env):
    login(env, 2)
    res = env.client.post("/users", json={
        "username": "evil_root", "password": "secret123", "is_superuser": True,
    })
    assert res.status_code == 403
    # owner 被 schema 的 Literal["admin","member"] 在 422 一层就拦下；
    # 端点里另有一道 403 兜底（防 schema 将来放开），两层都算安全
    res = env.client.post("/users", json={
        "username": "evil_owner", "password": "secret123", "tenant_role": "owner",
    })
    assert res.status_code in (403, 422)


def test_org_admin_cannot_create_admin_role_member(env):
    """组织管理员建人只能给「成员」角色 —— 授予管理员是平台动作。"""
    login(env, 2)
    res = env.client.post("/users", json={
        "username": "evil_admin", "password": "secret123",
        "tenant_role": "admin",
    })
    assert res.status_code == 403


def test_superuser_cannot_create_or_grant_superuser(env):
    """超管标记对所有人关闭：超级管理员由平台初始化指定（init_db 的 admin），
    界面与接口都不再授予/变更 —— 连平台超管也不能。"""
    login(env, 1)
    res = env.client.post("/users", json={
        "username": "new_root", "password": "secret123", "is_superuser": True,
    })
    assert res.status_code == 403
    res = env.client.patch("/users/3", json={"is_superuser": True})
    assert res.status_code == 403
    res = env.client.patch("/users/3", json={"is_superuser": False})
    assert res.status_code == 403


# ── 改成员：范围与字段双限制 ────────────────────────────────────────────────


def test_org_admin_cannot_touch_other_tenant_user(env):
    login(env, 2)
    res = env.client.patch("/users/4", json={"is_active": False})
    assert res.status_code == 403


def test_org_admin_cannot_touch_superuser(env):
    login(env, 2)
    res = env.client.patch("/users/1", json={"is_active": False})
    assert res.status_code == 403


def test_org_admin_cannot_change_platform_fields(env):
    login(env, 2)
    assert env.client.patch("/users/3", json={"tenant_id": 2}).status_code == 403
    assert env.client.patch("/users/3", json={"is_superuser": True}).status_code == 403
    # 允许的常规操作不受影响
    assert env.client.patch("/users/3", json={"is_active": False}).status_code == 200


def test_superuser_still_moves_user_across_tenants(env):
    login(env, 1)
    res = env.client.patch("/users/3", json={"tenant_id": 2})
    assert res.status_code == 200
    assert res.json()["tenant_id"] == 2


# ── 组织架构 / 角色 / 审计：对组织管理员开放，范围收在本组织 ────────────────


def test_org_admin_can_manage_org_units_and_roles_and_audit(env):
    login(env, 2)
    assert env.client.get("/org/units").status_code == 200
    # 只能看到本组织的组织单元
    unit_ids = {u["id"] for u in env.client.get("/org/units").json()}
    assert 1 in unit_ids and 2 not in unit_ids
    assert env.client.get("/org/roles").status_code == 200
    assert env.client.get("/org/permission-audit").status_code == 200
    # 建组织单元落在自己组织
    res = env.client.post("/org/units", json={"unit_type": "department", "name": "教务处"})
    assert res.status_code == 201
    assert res.json()["tenant_id"] == 1


def test_org_admin_cannot_remove_membership_of_other_tenant_unit(env):
    """越权防线：拿别家组织的 unit_id 删成员归属必须被拒。"""
    db = env.session()
    from app.models.tenant import UserOrgUnit

    db.add(UserOrgUnit(user_id=4, org_unit_id=2))  # 别家组织自己的归属
    db.commit()
    login(env, 2)
    res = env.client.delete("/org/members?user_id=4&org_unit_id=2")
    assert res.status_code == 404


def test_tenant_members_candidates_include_created_member(env):
    """组织架构/知识库成员的选人候选必须读 tenant_members(成员管理建人的写入目标)。

    回归:候选接口曾读工作流模块的 wf_tenant_members,两表拆分后新建的成员
    永远不出现在「添加成员」下拉里(「没有可添加的成员」)。
    """
    login(env, 2)
    # 建一个成员(落 tenant_members)
    created = env.client.post("/users", json={
        "username": "brand_new", "password": "secret123",
    })
    assert created.status_code == 201
    # 选人候选应包含他
    res = env.client.get("/org/tenant-members")
    assert res.status_code == 200
    names = {m["username"] for m in res.json()}
    assert "brand_new" in names
    assert "other_org" not in names  # 只返回本组织


def test_org_admin_cannot_list_tenants(env):
    """组织列表是平台运营动作，只对超管开放。"""
    login(env, 2)
    assert env.client.get("/org/tenants").status_code == 403


def test_context_returns_tenant_role(env):
    login(env, 2)
    res = env.client.get("/org/context")
    assert res.status_code == 200
    assert res.json()["tenant_role"] == "admin"
    login(env, 5)
    assert env.client.get("/org/context").json()["tenant_role"] is None
