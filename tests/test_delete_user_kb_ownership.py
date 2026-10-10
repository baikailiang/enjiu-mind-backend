"""删除成员时，知识库所有权的**转交**语义。

**起因（真实反馈）**：把一个成员删掉之后，他创建的知识库 `owner_id` 被置成 NULL，
于是「**自己创建的库突然不能导入知识了**」—— 而 `owner_id` 是 `can_write_kb` /
`can_manage_kb` 判定「自己人」的唯一凭据，置空之后：

- 该库对所有人（平台超管除外）**永久只读**：导入入口消失、上传接口 403；
- 而且**连自救都做不到** —— 加成员走 `can_manage_kb`，同样为假，
  组织里没有任何人能把它的权限恢复回来。

所以删除成员时必须把所有权**转交出去**，绝不能置空。接手人：
本组织所有者（`tenant_members.role='owner'`）优先，没有则交给执行删除的管理员。
两条路径都写进 `permission_audit`。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import users as users_router
from app.db.base_class import Base
from app.models.knowledge import KnowledgeBase
from app.models.tenant import PermissionAudit, Tenant, TenantMember
from app.models.user import User
from app.services import permission_service

ORG_OWNER = 1
ADMIN_ACTOR = 3
VICTIM = 2
BYSTANDER = 4
KB_ID = 7


def _env(*, with_org_owner: bool):
    """一个组织：owner(1) / 被删的成员(2) / 执行删除的管理员(3) / 旁观者(4)。

    `with_org_owner=False` 用来验证「组织没有所有者时转交给执行人」。
    """
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    Base.metadata.create_all(bind=engine)

    with SessionFactory() as db:
        db.add(Tenant(id=1, name="示例组织"))
        for uid, name in (
            (ORG_OWNER, "org-owner"), (VICTIM, "leaver"),
            (ADMIN_ACTOR, "ops-admin"), (BYSTANDER, "bystander"),
        ):
            db.add(User(id=uid, username=name, hashed_password="x", tenant_id=1))
        if with_org_owner:
            db.add(TenantMember(tenant_id=1, user_id=ORG_OWNER, role="owner"))
        db.add(TenantMember(tenant_id=1, user_id=ADMIN_ACTOR, role="admin"))
        db.add(TenantMember(tenant_id=1, user_id=VICTIM, role="member"))
        # 被删的人建了两个库：一个还在，一个已软删（软删的也要一并转交）
        db.add(KnowledgeBase(id=KB_ID, name="离职者建的库", description="d",
                             tenant_id=1, visibility="PUBLIC_TENANT", owner_id=VICTIM))
        db.add(KnowledgeBase(id=KB_ID + 1, name="离职者建的库(已删)", description="d",
                             tenant_id=1, visibility="PUBLIC_TENANT", owner_id=VICTIM,
                             is_deleted=True))
        db.add(KnowledgeBase(id=KB_ID + 2, name="别人的库", description="d",
                             tenant_id=1, visibility="PUBLIC_TENANT",
                             owner_id=BYSTANDER))
        db.commit()

    state = {"user_id": ADMIN_ACTOR}

    def override_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        with SessionFactory() as db:
            u = db.get(User, state["user_id"])
            return SimpleNamespace(id=u.id, is_active=True, is_superuser=u.is_superuser,
                                   tenant_id=u.tenant_id, username=u.username)

    def override_ctx():
        with SessionFactory() as db:
            return permission_service.resolve_permission_context(
                db, db.get(User, state["user_id"])
            )

    app = FastAPI()
    app.include_router(users_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state,
                           session_factory=SessionFactory)


def _owners(env) -> dict[int, int | None]:
    with env.session_factory() as db:
        from sqlalchemy import select

        rows = db.execute(
            select(KnowledgeBase.id, KnowledgeBase.owner_id)
        ).all()
        return {int(kid): oid for kid, oid in rows}


class TestDeleteUserTransfersKbOwnership:
    def test_org_owner_inherits(self):
        """本组织所有者优先接手，而不是「谁点的删除谁拿」。"""
        env = _env(with_org_owner=True)
        env.state["user_id"] = ADMIN_ACTOR
        resp = env.client.delete(f"/users/{VICTIM}")
        assert resp.status_code == 204, resp.text

        owners = _owners(env)
        assert owners[KB_ID] == ORG_OWNER
        assert owners[KB_ID + 1] == ORG_OWNER          # 软删的库同样转交
        assert owners[KB_ID + 2] == BYSTANDER          # 别人的库不许动
        assert None not in owners.values()             # 关键：绝不留下无主库

    def test_falls_back_to_actor_when_no_org_owner(self):
        """组织没有所有者时，交给执行删除的管理员 —— 兜底值一定存在。"""
        env = _env(with_org_owner=False)
        env.state["user_id"] = ADMIN_ACTOR
        assert env.client.delete(f"/users/{VICTIM}").status_code == 204

        owners = _owners(env)
        assert owners[KB_ID] == ADMIN_ACTOR
        assert owners[KB_ID + 1] == ADMIN_ACTOR
        assert owners[KB_ID + 2] == BYSTANDER
        assert None not in owners.values()

    def test_owner_can_still_import_after_handover(self):
        """转交后的实际效果：新所有者（组织所有者）能导入，且能加回原创建人。"""
        env = _env(with_org_owner=True)
        env.state["user_id"] = ADMIN_ACTOR
        assert env.client.delete(f"/users/{VICTIM}").status_code == 204

        env.state["user_id"] = ORG_OWNER
        with env.session_factory() as db:
            kb = db.get(KnowledgeBase, KB_ID)
            ctx = permission_service.resolve_permission_context(db, db.get(User, ORG_OWNER))
            assert permission_service.can_write_kb(db, kb, ctx) is True
            assert permission_service.can_manage_kb(db, kb, ctx) is True

    def test_audit_records_the_transfer(self):
        """审计里能看到「转交了几个库、给了谁」—— 事后追责的依据。"""
        import json

        env = _env(with_org_owner=True)
        env.state["user_id"] = ADMIN_ACTOR
        assert env.client.delete(f"/users/{VICTIM}").status_code == 204

        with env.session_factory() as db:
            from sqlalchemy import select

            row = db.scalar(
                select(PermissionAudit).where(
                    PermissionAudit.action == "delete_user",
                    PermissionAudit.target == f"user:{VICTIM}",
                )
            )
            assert row is not None
            detail = json.loads(str(row.detail))
            assert detail["kb_transferred"] == 2
            assert detail["kb_successor"] == [ORG_OWNER]

        # 审计是「记账」，落库才是事实 —— 两边都断言，防止只算不写
        assert _owners(env)[KB_ID] == ORG_OWNER

    def test_cannot_delete_superuser_or_self(self):
        """回归：防误删的两条红线不受本次改动影响。"""
        env = _env(with_org_owner=True)
        env.state["user_id"] = ADMIN_ACTOR
        assert env.client.delete(f"/users/{ADMIN_ACTOR}").status_code == 400  # 自己
        with env.session_factory() as db:
            db.add(User(id=99, username="root", hashed_password="x",
                        tenant_id=1, is_superuser=True))
            db.commit()
        # 超管目标：非超管执行人被 `_assert_target_in_scope` 挡在 403
        # （超管执行人则会在 is_superuser 分支拿到 400）—— 两条路都拒。
        assert env.client.delete("/users/99").status_code == 403
        with env.session_factory() as db:
            assert db.get(User, 99) is not None  # 确认没被删掉
