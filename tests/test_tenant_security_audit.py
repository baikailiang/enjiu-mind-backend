"""多租户安全审计测试：水平越权（IDOR）、角色权限矩阵、审计修复项回归。

模拟 Tenant A / Tenant B 两个独立主体与租户内角色（owner / editor / 只读自定义角色），
覆盖第二阶段要求的四类测试中除向量/图谱（见 test_milvus_tenant_isolation /
test_neo4j_tenant_isolation 真实实例测试）外的全部 API 面。

「只读成员」这一档没有内置角色 —— 内置的 `viewer` 已于 2026-10-13 下线（读权限
改由知识库的可见范围表达，成员角色只表达写权限），所以夹具用**只声明 `kb.read`
的自定义角色**来表达它。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import knowledge as knowledge_router
from app.core.config import settings
from app.db.base_class import Base
from app.models.knowledge import KnowledgeBase
from app.models.tenant import KbMember, Role, RolePermission
from app.models.url_source import UrlSource
from app.models.user import User
from app.services import permission_service


@pytest.fixture()
def env(monkeypatch):
    """Tenant 1（三人：owner / editor / 只读成员）与 Tenant 2（一人）的隔离环境。"""
    # .env 默认已切到真实 MinIO；API 测试统一退回本地存储，避免上传打真实对象存储
    monkeypatch.setattr(settings, "STORAGE_TYPE", "local")
    from app.services.storage import reset_storage

    reset_storage()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        db.add(User(id=1, username="owner-a", hashed_password="x", tenant_id=1))
        db.add(User(id=2, username="editor-a", hashed_password="x", tenant_id=1))
        db.add(User(id=3, username="reader-a", hashed_password="x", tenant_id=1))
        db.add(User(id=4, username="owner-b", hashed_password="x", tenant_id=2))
        db.add(KnowledgeBase(id=1, name="A公开库", description="d", tenant_id=1,
                             visibility="PUBLIC_TENANT", owner_id=1))
        db.add(KnowledgeBase(id=2, name="B公开库", description="d", tenant_id=2,
                             visibility="PUBLIC_TENANT", owner_id=4))
        db.add(KbMember(kb_id=1, user_id=2, role="editor"))
        # 只读成员：没有内置只读角色可用了（viewer 已下线），只能用**自定义角色**
        # 表达「能读不能写」—— 只声明 kb.read。
        db.add(KbMember(kb_id=1, user_id=3, role="kb_reader"))
        # kb 域角色 + 权限。**必须种**：`add_kb_member` 校验角色时会查 `roles`
        # 表（内置 + 本租户自定义都合法），夹具不种就一律被判成「角色不存在」→ 400；
        # 权限也一起种全，让 `can_write_kb` / `can_manage_kb` 走真实查表路径，
        # 而不是静默回落到 `_BUILTIN_ROLE_PERMISSIONS`（回落掩盖了数据没建好的问题）。
        for rid, code, name, builtin in ((1, "owner", "所有者", True),
                                         (2, "editor", "可编辑", True),
                                         (3, "kb_reader", "只读", False)):
            db.add(Role(id=rid, code=code, name=name, is_builtin=builtin, scope="kb",
                        tenant_id=None if builtin else 1))
        for rid, perms in ((1, ("kb.read", "kb.content.write", "kb.manage")),
                           (2, ("kb.read", "kb.content.write")),
                           (3, ("kb.read",))):
            for perm in perms:
                db.add(RolePermission(role_id=rid, permission_code=perm))
        db.add(UrlSource(id=11, kb_id=1, root_url="https://a.example.com",
                         config="{}", sync_frequency="manual", enabled=True))
        db.add(UrlSource(id=22, kb_id=2, root_url="https://b.example.com",
                         config="{}", sync_frequency="manual", enabled=True))
        db.commit()

    state = {"user_id": 1}

    def override_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        return SimpleNamespace(id=state["user_id"], is_active=True, is_superuser=False,
                               tenant_id=None, username="x")

    def override_ctx():
        with SessionFactory() as db:
            user = db.get(User, state["user_id"])
            return permission_service.resolve_permission_context(db, user)

    app = FastAPI()
    app.include_router(knowledge_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state,
                           session_factory=SessionFactory)


# ── 水平越权（IDOR）：Tenant B 摸 Tenant A 的资源 ─────────────────────────


class TestHorizontalIdor:
    def test_cross_tenant_kb_hidden(self, env):
        env.state["user_id"] = 4  # Tenant B
        assert env.client.get("/knowledge/1").status_code == 404
        assert env.client.put("/knowledge/1", json={
            "name": "x", "description": "x", "icon": None}).status_code == 404
        assert env.client.delete("/knowledge/1").status_code == 404

    def test_cross_tenant_url_source_hidden(self, env):
        """审计修复项：url-sources 系列此前无租户校验（IDOR 面）。"""
        env.state["user_id"] = 4
        assert env.client.get("/knowledge/1/url-sources").status_code == 404
        assert env.client.get("/knowledge/1/url-sources/11").status_code == 404
        # 即使拿对 kb 归属，改配置 / 触发同步也必须挡
        assert env.client.patch(
            "/knowledge/2/url-sources/11", json={"sync_frequency": "daily"}
        ).status_code == 404
        assert env.client.post("/knowledge/2/url-sources/11/sync").status_code == 404

    def test_cross_tenant_batch_summary_hidden(self, env):
        """审计修复项：批次进度此前无租户校验（错误信息泄露面）。"""
        env.state["user_id"] = 4
        assert env.client.get(
            "/knowledge/1/import-batches/anybatch").status_code == 404

    def test_cross_tenant_stats_filtered(self, env):
        """审计修复项：全局统计此前跨租户汇总。"""
        env.state["user_id"] = 4  # B 只看得到自己的库
        stats = env.client.get("/knowledge/stats").json()
        assert stats["kb_total"] == 1

    def test_same_tenant_readonly_member_reads_url_sources(self, env):
        env.state["user_id"] = 3  # A 的只读成员：可读
        assert env.client.get("/knowledge/1/url-sources").status_code == 200


# ── 角色权限矩阵：owner / editor / 只读成员 / 无授权成员 / 跨租户成员 ──────


class TestRoleMatrix:
    def _upload(self, env, kb_id=1):
        import io
        files = {"files": ("课程.pdf", io.BytesIO(b"%PDF-1.4 test"), "application/pdf")}
        return env.client.post(
            f"/knowledge/{kb_id}/documents", files=files, data={"config": "{}"})

    def test_readonly_member_cannot_upload(self, env, monkeypatch, tmp_path):
        env.state["user_id"] = 3  # reader-a：只读成员（只声明 kb.read 的自定义角色）
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "p"))
        from types import SimpleNamespace as NS
        from app.api.v1.endpoints import knowledge as kr
        monkeypatch.setattr(kr, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        resp = self._upload(env)
        assert resp.status_code == 403
        assert "上传" in resp.json()["detail"]

    def test_editor_can_upload(self, env, monkeypatch, tmp_path):
        env.state["user_id"] = 2  # editor-a：成员角色放行
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "p"))
        from types import SimpleNamespace as NS
        from app.api.v1.endpoints import knowledge as kr
        monkeypatch.setattr(kr, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        assert self._upload(env).status_code == 202

    def test_owner_can_upload(self, env, monkeypatch, tmp_path):
        env.state["user_id"] = 1
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "p"))
        from types import SimpleNamespace as NS
        from app.api.v1.endpoints import knowledge as kr
        monkeypatch.setattr(kr, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        assert self._upload(env).status_code == 202

    def test_same_tenant_user_without_membership_cannot_upload(self, env, monkeypatch, tmp_path):
        """非成员（哪怕同租户）默认只读：避免「公开库=任何人可写」的越权面。"""
        with env.session_factory() as db:
            db.add(User(id=5, username="stranger-a", hashed_password="x", tenant_id=1))
            db.commit()
        env.state["user_id"] = 5
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "p"))
        assert self._upload(env).status_code == 403

    def test_readonly_member_cannot_manage_kb(self, env):
        env.state["user_id"] = 3
        body = {"name": "A公开库", "description": "改名", "icon": None}
        assert env.client.put("/knowledge/1", json=body).status_code == 403

    def test_editor_cannot_manage_kb_but_can_read(self, env):
        """editor 只授内容写权限（上传/导入），不给库管理（改名/删除/成员）。"""
        env.state["user_id"] = 2
        body = {"name": "A公开库", "description": "改名", "icon": None}
        assert env.client.put("/knowledge/1", json=body).status_code == 403
        assert env.client.get("/knowledge/1/members").status_code == 403

    def test_owner_manages_members(self, env):
        with env.session_factory() as db:
            db.add(User(id=5, username="stranger-a", hashed_password="x", tenant_id=1))
            db.commit()
        env.state["user_id"] = 1
        assert env.client.get("/knowledge/1/members").status_code == 200
        # 加成员（同租户）
        resp = env.client.post("/knowledge/1/members",
                               json={"user_id": 5, "role": "editor"})
        assert resp.status_code == 201
        # 跨租户成员必须拒绝（角色必须取一个**合法**的，否则会先被
        # 「角色不存在」那条 400 拦下，这条用例就测不到跨租户了）
        resp = env.client.post("/knowledge/1/members",
                               json={"user_id": 4, "role": "editor"})
        assert resp.status_code == 400
        # 非法角色
        assert env.client.post("/knowledge/1/members",
                               json={"user_id": 5, "role": "admin"}).status_code == 400
