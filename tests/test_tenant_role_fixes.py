"""多租户角色隔离修复项的回归测试。

对应一次只读审计发现的 6 个问题，逐条钉住（每条用例的 docstring 写明修复前
的表现，防止将来被"优化"回去）：

1. 知识库成员**降级不生效** —— editor 改成只读角色后仍能上传；
2. 内置角色 `owner` 授到知识库成员上**零权限**；
3. 本租户**自定义 kb 角色**授了也零权限（见 test_kb_role_permissions.py 的两条）；
4. 撤销授权时**审计 actor 记成被撤销者**；
5. **无主库代管缺租户校验** —— 任一租户的 owner/admin 能接管别家的无主库；
6. `role_permissions` **无租户过滤** —— 同名角色跨租户时权限并成一份。

外加两条顺手补上的边界：组织成员只能加本组织的人；删自定义角色要连
`kb_members` 那头一起查在用情况。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import (
    get_current_active_user,
    get_db,
    get_permission_context,
)
from app.api.v1.endpoints import knowledge as knowledge_router
from app.api.v1.endpoints import org as org_router
from app.core.config import settings
from app.db.base_class import Base
from app.models.knowledge import KnowledgeBase
from app.models.tenant import (
    Grant,
    KbMember,
    OrgUnit,
    PermissionAudit,
    Role,
    RolePermission,
    TenantMember,
)
from app.models.user import User
from app.services import permission_service
from app.services.storage import reset_storage

KB_A = 1        # tenant 1，owner_id=1
KB_ORPHAN_A = 3  # tenant 1，owner_id 为空（合法代管路径的对照）
KB_NULL = 5     # tenant_id 为空且 owner_id 为空（缺租户校验时才可能被接管）

TENANT_A, TENANT_B = 1, 2

_KB_PERMS = {
    "owner": ("kb.read", "kb.content.write", "kb.manage"),
    "editor": ("kb.read", "kb.content.write"),
}

#: 只读档的 code。生产里**没有内置只读角色**（viewer 已于 2026-10-13 下线：
#: 能不能读由知识库的可见范围表达，成员角色只表达写权限），所以「只读成员」只能
#: 用自定义角色表达 —— 只声明 kb.read。下面用它充当「降级目标 / 升级起点」。
KB_READONLY = "kb_reader"


def _env(monkeypatch, tmp_path):
    """两个租户 + kb/org 两套内置角色 + 三个知识库。"""
    monkeypatch.setattr(settings, "STORAGE_TYPE", "local")
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
    reset_storage()

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    Base.metadata.create_all(bind=engine)

    with SessionFactory() as db:
        # 1=A租户owner 2=editor 3=只读 4=A租户普通成员 6=B租户owner 7=B租户admin
        for uid, name, tid in ((1, "owner_a", TENANT_A), (2, "editor_a", TENANT_A),
                               (3, "reader_a", TENANT_A), (4, "member_a", TENANT_A),
                               (6, "owner_b", TENANT_B), (7, "admin_b", TENANT_B)):
            db.add(User(id=uid, username=name, hashed_password="x", is_active=True,
                        tenant_id=tid))
        db.add(User(id=9, username="root", hashed_password="x", is_active=True,
                    is_superuser=True, tenant_id=TENANT_A))

        # 内置 kb 角色（owner / editor）—— 真实库里是数据，所以落到表里。
        for rid, code, name in ((1, "owner", "所有者"), (2, "editor", "可编辑")):
            db.add(Role(id=rid, code=code, name=name, is_builtin=True, scope="kb"))
        for rid, perms in ((1, _KB_PERMS["owner"]), (2, _KB_PERMS["editor"])):
            for perm in perms:
                db.add(RolePermission(role_id=rid, permission_code=perm))
        # 只读档是**自定义角色**（内置只读角色 viewer 已下线）：只声明 kb.read。
        db.add(Role(id=3, code=KB_READONLY, name="只读", is_builtin=False, scope="kb",
                    tenant_id=TENANT_A))
        db.add(RolePermission(role_id=3, permission_code="kb.read"))

        db.add(KnowledgeBase(id=KB_A, name="A库", description="d",
                             tenant_id=TENANT_A, visibility="PUBLIC_TENANT", owner_id=1))
        db.add(KnowledgeBase(id=KB_ORPHAN_A, name="A无主库", description="d",
                             tenant_id=TENANT_A, visibility="PUBLIC_TENANT",
                             owner_id=None))
        db.add(KnowledgeBase(id=KB_NULL, name="NULL租户无主库", description="d",
                             tenant_id=None, visibility="PUBLIC_TENANT", owner_id=None))

        db.add(OrgUnit(id=1, tenant_id=TENANT_A, unit_type="department",
                       name="软件工程系"))
        db.add(OrgUnit(id=2, tenant_id=TENANT_B, unit_type="department",
                       name="别家系"))

        db.add(TenantMember(tenant_id=TENANT_A, user_id=1, role="owner"))
        db.add(TenantMember(tenant_id=TENANT_A, user_id=4, role="member"))
        db.add(TenantMember(tenant_id=TENANT_B, user_id=6, role="owner"))
        db.add(TenantMember(tenant_id=TENANT_B, user_id=7, role="admin"))
        db.commit()

    state = {"user_id": 1}

    def override_db():
        d = SessionFactory()
        try:
            yield d
        finally:
            d.close()

    def override_user():
        return SimpleNamespace(id=state["user_id"], is_active=True, is_superuser=False,
                               tenant_id=None, username="x")

    def override_ctx():
        with SessionFactory() as d:
            return permission_service.resolve_permission_context(
                d, d.get(User, state["user_id"])
            )

    app = FastAPI()
    app.include_router(knowledge_router.router)
    app.include_router(org_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx

    knowledge_router.run_import_task = SimpleNamespace(
        delay=lambda *a, **kw: SimpleNamespace())
    knowledge_router.cleanup_deleted_task = SimpleNamespace(
        delay=lambda *a, **kw: SimpleNamespace())

    return SimpleNamespace(client=TestClient(app), state=state,
                           session_factory=SessionFactory)


def _detail(env, kb_id, uid):
    env.state["user_id"] = uid
    r = env.client.get(f"/knowledge/{kb_id}")
    if r.status_code != 200:
        return None
    body = r.json()
    return {"can_write": body["can_write"], "can_manage": body["can_manage"]}


def _upload(env, kb_id, uid):
    env.state["user_id"] = uid
    return env.client.post(
        f"/knowledge/{kb_id}/documents",
        files={"files": ("a.pdf", b"%PDF-1.4 x", "application/pdf")},
        data={"config": "{}"},
    ).status_code


def _add_member(env, kb_id, actor_id, user_id, role):
    env.state["user_id"] = actor_id
    return env.client.post(f"/knowledge/{kb_id}/members",
                           json={"user_id": user_id, "role": role})


class TestKbMemberRoleChange:
    """问题 1：改成员角色必须是**整份替换**，降级要真的收回权限。"""

    def test_downgrade_editor_to_readonly_revokes_write(self, monkeypatch, tmp_path):
        """修复前：`grants` 里 editor 那行不删，读侧 union 取更高的 editor，
        降级接口返回 201、成员列表也显示新角色，实际仍能上传。

        （内置只读角色 viewer 已于 2026-10-13 下线，降级目标改用只声明 kb.read 的
        自定义角色 —— 测的是"整份替换"这个行为本身，与目标角色是谁无关。）
        """
        env = _env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.add(KbMember(kb_id=KB_A, user_id=2, role="editor"))
            db.add(Grant(tenant_id=TENANT_A, subject_type="user", subject_id=2,
                         resource_type="kb", resource_id=KB_A, role_id=2,
                         granted_by=1))
            db.commit()

        assert _upload(env, KB_A, 2) in (200, 202)          # 降级前能写

        assert _add_member(env, KB_A, 1, 2, KB_READONLY).status_code == 201

        assert _detail(env, KB_A, 2) == {"can_write": False, "can_manage": False}
        assert _upload(env, KB_A, 2) == 403

        with env.session_factory() as db:
            role_ids = [
                int(r) for r in db.scalars(
                    select(Grant.role_id).where(
                        Grant.resource_type == "kb", Grant.resource_id == KB_A,
                        Grant.subject_id == 2,
                    )
                ).all()
            ]
            # 只剩只读角色（id=3）；editor（id=2）那行必须已经清掉
            assert role_ids == [3]

    def test_upgrade_readonly_to_editor_takes_effect(self, monkeypatch, tmp_path):
        """反向：升权同样要生效，且不会留下两条授权。"""
        env = _env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.add(KbMember(kb_id=KB_A, user_id=2, role=KB_READONLY))
            db.add(Grant(tenant_id=TENANT_A, subject_type="user", subject_id=2,
                         resource_type="kb", resource_id=KB_A, role_id=3,
                         granted_by=1))
            db.commit()

        assert _upload(env, KB_A, 2) == 403
        assert _add_member(env, KB_A, 1, 2, "editor").status_code == 201
        assert _upload(env, KB_A, 2) in (200, 202)
        assert _detail(env, KB_A, 2) == {"can_write": True, "can_manage": False}

    def test_builtin_owner_role_on_kb_is_honored(self, monkeypatch, tmp_path):
        """问题 2：把成员角色设成内置「所有者」时，他就是库管理员。

        修复前 `kb_write_role` 只认写死的两个字面量（当时的 editor / viewer），
        `owner` 被丢弃 → 接口 201、列表显示「所有者」，实际 can_write/can_manage 全为假。
        """
        env = _env(monkeypatch, tmp_path)
        assert _add_member(env, KB_A, 1, 4, "owner").status_code == 201

        assert _detail(env, KB_A, 4) == {"can_write": True, "can_manage": True}
        assert _upload(env, KB_A, 4) in (200, 202)
        env.state["user_id"] = 4
        assert env.client.get(f"/knowledge/{KB_A}/members").status_code == 200


class TestRevokeAuditActor:
    """问题 4：撤销授权的审计必须记**操作者**，否则事后无法追溯。"""

    def test_remove_member_audits_the_operator(self, monkeypatch, tmp_path):
        """修复前 `revoke_kb_role` 把 actor 记成被撤销者，看起来像「自己撤自己」。"""
        env = _env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.add(KbMember(kb_id=KB_A, user_id=2, role="editor"))
            db.add(Grant(tenant_id=TENANT_A, subject_type="user", subject_id=2,
                         resource_type="kb", resource_id=KB_A, role_id=2,
                         granted_by=1))
            db.commit()

        env.state["user_id"] = 1  # owner 亲自移除 user2
        assert env.client.delete(f"/knowledge/{KB_A}/members/2").status_code == 204

        with env.session_factory() as db:
            row = db.scalars(
                select(PermissionAudit)
                .where(PermissionAudit.action == "revoke")
                .order_by(PermissionAudit.id.desc())
            ).first()
            assert row is not None
            assert int(row.actor_id) == 1, "审计应记操作者(1)，不是被撤销者(2)"
            assert row.target == f"kb:{KB_A}:user:2"


class TestOwnerlessTakeoverTenantGuard:
    """问题 5：无主库代管必须限定在**库所属租户**内。"""

    def test_same_tenant_governor_can_take_over(self, monkeypatch, tmp_path):
        """合法路径不能被改坏：本租户 owner/admin 仍可接管本租户的无主库。"""
        env = _env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.add(TenantMember(tenant_id=TENANT_A, user_id=7, role="admin"))
            db.commit()
        # user7 的租户是 2，这里只验证 tenant1 的 owner（user1）
        assert _detail(env, KB_ORPHAN_A, 1) == {"can_write": True, "can_manage": True}
        assert _upload(env, KB_ORPHAN_A, 1) in (200, 202)

    def test_other_tenant_governor_cannot_take_over_null_tenant_kb(
        self, monkeypatch, tmp_path
    ):
        """修复前：`tenant_id` 为空的无主库能被**任意**租户的 owner/admin 接管
        （读侧对 NULL 租户是放行的存量兼容，代管那条路径又没校验租户）。"""
        env = _env(monkeypatch, tmp_path)
        for uid in (6, 7):  # B 租户 owner / admin
            assert _detail(env, KB_NULL, uid) == {"can_write": False,
                                                  "can_manage": False}
            assert _upload(env, KB_NULL, uid) == 403
            env.state["user_id"] = uid
            assert env.client.delete(f"/knowledge/{KB_NULL}").status_code == 403

    def test_other_tenant_governor_cannot_take_over_owned_kb(self, monkeypatch, tmp_path):
        """回归：别的租户连有主库的边都不该碰到（本来就是 404）。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = 6
        assert env.client.get(f"/knowledge/{KB_A}").status_code == 404


class TestRolePermissionsTenantScope:
    """问题 6：同名角色跨租户时不能把权限并成一份。"""

    @staticmethod
    def _seed_same_code_roles(env):
        with env.session_factory() as db:
            # A 租户只读；B 租户全量 —— code 相同（DB 层 uq_role_tenant_code 拦不住）
            db.add(Role(id=100, code="dept_lead", name="A系负责人",
                        is_builtin=False, scope="org", tenant_id=TENANT_A))
            db.add(RolePermission(role_id=100, permission_code="model.read"))
            db.add(Role(id=101, code="dept_lead", name="B系负责人",
                        is_builtin=False, scope="org", tenant_id=TENANT_B))
            for perm in ("model.read", "model.create", "model.update", "model.delete"):
                db.add(RolePermission(role_id=101, permission_code=perm))
            db.commit()

    def test_role_permissions_filters_by_tenant(self, monkeypatch, tmp_path):
        env = _env(monkeypatch, tmp_path)
        self._seed_same_code_roles(env)
        with env.session_factory() as db:
            assert permission_service.role_permissions(
                db, "dept_lead", tenant_id=TENANT_A) == frozenset({"model.read"})
            assert permission_service.role_permissions(
                db, "dept_lead", tenant_id=TENANT_B) == frozenset(
                {"model.read", "model.create", "model.update", "model.delete"})

    def test_model_permissions_do_not_borrow_other_tenant_role(
        self, monkeypatch, tmp_path
    ):
        """修复前：A 租户成员挂了 `dept_lead` 会拿到 B 租户那份全量模型权限。"""
        env = _env(monkeypatch, tmp_path)
        self._seed_same_code_roles(env)
        with env.session_factory() as db:
            db.query(TenantMember).filter(
                TenantMember.tenant_id == TENANT_A, TenantMember.user_id == 4
            ).update({"org_role_code": "dept_lead"})
            db.commit()
        with env.session_factory() as db:
            ctx = permission_service.resolve_permission_context(db, db.get(User, 4))
            assert permission_service.model_permissions_for(db, ctx) == frozenset(
                {"model.read"})

    def test_builtin_roles_still_resolve_without_tenant_match(self, monkeypatch, tmp_path):
        """内置角色（tenant_id 为空）在任何租户下都照旧可取到权限。"""
        env = _env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            assert permission_service.role_permissions(
                db, "editor", tenant_id=TENANT_B) == frozenset(
                {"kb.read", "kb.content.write"})


class TestOrgMemberAndRoleGuards:
    """顺手补上的两条边界（审计附带发现）。"""

    def test_cannot_add_other_tenant_user_into_org(self, monkeypatch, tmp_path):
        """修复前 `assign_member` 只校验「组织归本租户」，不校验「人是谁」。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = 1
        r = env.client.post("/org/members",
                            json={"user_id": 6, "org_unit_id": 1})
        assert r.status_code == 400
        # 本租户的人照常能加
        r = env.client.post("/org/members",
                            json={"user_id": 4, "org_unit_id": 1})
        assert r.status_code == 201

    def test_delete_role_rejects_when_kb_members_still_reference_it(
        self, monkeypatch, tmp_path
    ):
        """修复前在用检查只查 `grants`，漏掉按 code 存的 `kb_members`。"""
        env = _env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.add(Role(id=200, code="kb_curator", name="库管理员",
                        is_builtin=False, scope="kb", tenant_id=TENANT_A))
            db.add(RolePermission(role_id=200, permission_code="kb.read"))
            # 只挂在旧表上，grants 里没有引用
            db.add(KbMember(kb_id=KB_A, user_id=3, role="kb_curator"))
            db.commit()

        env.state["user_id"] = 1
        assert env.client.delete("/org/roles/200").status_code == 409

        with env.session_factory() as db:
            db.query(KbMember).filter(KbMember.role == "kb_curator").delete()
            db.commit()
        env.state["user_id"] = 1
        assert env.client.delete("/org/roles/200").status_code == 204
