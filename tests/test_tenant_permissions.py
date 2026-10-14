"""多租户与组织权限测试：钥匙包矩阵、Milvus 前置过滤、图谱剪枝、API 隔离与存量兼容。

覆盖三类验收（对应测试验证清单）：
1. 不同租户隔离（tenant_id 边界，跨租户不可见）
2. 租户内多角色隔离（PUBLIC / SCOPE / PRIVATE × 普通用户 / 组织成员 / 所有者 / 管理员）
3. 存量旧数据兼容（NULL 标签回退公开、旧 SQLite 图谱库自动补列、旧 Milvus 集合双模式）
"""
import json
import sqlite3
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
from app.models.tenant import KbMember, OrgUnit, Role, RolePermission, Tenant, UserOrgUnit
from app.models.user import User
from app.services import permission_service
from app.services.permission_service import (
    KB_PERM_CONTENT_WRITE,
    KB_PERM_MANAGE,
    KB_PERM_READ,
    PermissionContext,
)


# ═════════════════════════ 钥匙包判定矩阵 ═════════════════════════════════


def _ctx(user_id=10, tenant_id=1, scopes=(), superuser=False):
    return PermissionContext(
        user_id=user_id, tenant_id=tenant_id,
        is_superuser=superuser, org_scopes=frozenset(scopes),
    )


class TestCanReadRow:
    """可见性矩阵：一行一个语义。"""

    def test_public_readable_by_anyone_in_tenant(self):
        ctx = _ctx(user_id=10, tenant_id=1)
        assert ctx.can_read_row(tenant_id=1, visibility="PUBLIC_TENANT", scope_id=None, owner_id=99)

    def test_cross_tenant_never_visible(self):
        ctx = _ctx(user_id=10, tenant_id=1)
        assert not ctx.can_read_row(tenant_id=2, visibility="PUBLIC_TENANT", scope_id=None, owner_id=10)
        # 超级管理员也不跨租户（跨租户属平台运维，不属于业务权限）
        assert not _ctx(superuser=True).can_read_row(tenant_id=2, visibility="PUBLIC_TENANT", scope_id=None, owner_id=10)

    def test_scope_visible_only_with_matching_key(self):
        member = _ctx(scopes={5, 7})
        outsider = _ctx(scopes={9})
        row = dict(tenant_id=1, visibility="SCOPE", scope_id=5, owner_id=99)
        assert member.can_read_row(**row)
        assert not outsider.can_read_row(**row)

    def test_scope_visible_with_inherited_key_set(self):
        # 祖先链扩展发生在 resolve（见 test_org_scopes_include_ancestors）：
        # 班级成员的钥匙包解析后是 {5, 3}，这里验证含祖先钥匙的集合能开院系的锁
        resolved_keys = _ctx(scopes={5, 3})
        assert resolved_keys.can_read_row(tenant_id=1, visibility="SCOPE", scope_id=3, owner_id=99)

    def test_private_only_owner_or_superuser(self):
        row = dict(tenant_id=1, visibility="PRIVATE", scope_id=None, owner_id=10)
        assert _ctx(user_id=10).can_read_row(**row)
        assert not _ctx(user_id=11).can_read_row(**row)
        assert _ctx(user_id=11, superuser=True).can_read_row(**row)

    def test_legacy_null_labels_fallback_public(self):
        """存量兼容红线：NULL 标签按「默认租户 + 公开」处理，不抛不拒。"""
        ctx = _ctx(user_id=10, tenant_id=1)
        assert ctx.can_read_row(tenant_id=None, visibility=None, scope_id=None, owner_id=None)

    def test_unknown_visibility_falls_back_public(self):
        """认不出的可见性值宁可多显示（不能让存量数据不可查）。"""
        assert _ctx().can_read_row(tenant_id=1, visibility="WEIRD", scope_id=None, owner_id=1)

    def test_superuser_sees_all_in_tenant(self):
        assert _ctx(superuser=True).can_read_row(tenant_id=1, visibility="PRIVATE", scope_id=None, owner_id=99)


class TestManageAndPrefilter:
    def test_can_manage_owner_or_superuser(self):
        assert _ctx(user_id=10).can_manage_row(owner_id=10)
        assert not _ctx(user_id=10).can_manage_row(owner_id=11)
        assert _ctx(user_id=10, superuser=True).can_manage_row(owner_id=11)

    def test_milvus_prefilter_expression(self):
        expr = _ctx(user_id=10, scopes={5, 3}).milvus_prefilter()
        assert expr == (
            'tenant_id == 1 and (visibility == "PUBLIC_TENANT"'
            " or scope_id in [3, 5] or owner_id == 10)"
        )

    def test_milvus_prefilter_superuser_is_tenant_wide(self):
        assert _ctx(superuser=True).milvus_prefilter() == "tenant_id == 1"

    def test_milvus_prefilter_without_scopes(self):
        assert _ctx(user_id=7).milvus_prefilter() == (
            'tenant_id == 1 and (visibility == "PUBLIC_TENANT" or owner_id == 7)'
        )


# ═════════════════════════ 上下文解析与兜底 ═══════════════════════════════


class TestResolveContext:
    def _db(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                               poolclass=StaticPool)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        import app.models.base  # noqa: F401
        Base.metadata.create_all(bind=engine)
        return Session()

    def test_user_without_tenant_falls_back_to_default(self):
        db = self._db()
        db.add(User(id=1, username="u1", hashed_password="x"))
        db.commit()
        ctx = permission_service.resolve_permission_context(db, db.get(User, 1))
        assert ctx.tenant_id == 1  # DEFAULT_TENANT_ID
        assert ctx.org_scopes == frozenset()

    def test_org_scopes_include_ancestors(self):
        db = self._db()
        db.add(User(id=2, username="u2", hashed_password="x", tenant_id=1))
        db.add(OrgUnit(id=3, tenant_id=1, unit_type="college", name="信息学院"))
        db.add(OrgUnit(id=5, tenant_id=1, unit_type="class", name="2301班", parent_id=3))
        db.add(UserOrgUnit(user_id=2, org_unit_id=5))
        db.commit()
        ctx = permission_service.resolve_permission_context(db, db.get(User, 2))
        assert ctx.org_scopes == {5, 3}  # 直接归属 + 父级继承

    def test_broken_db_never_raises(self):
        """组织表查询炸了也不能把请求打成 500（红线兜底）。"""
        class ExplodingDB:
            def scalars(self, *a, **kw):
                raise RuntimeError("db down")

        ctx = permission_service.resolve_permission_context(
            ExplodingDB(), SimpleNamespace(id=9, is_superuser=False, tenant_id=2)
        )
        assert ctx.tenant_id == 2 and ctx.org_scopes == frozenset()

    def test_tenant_hint_only_used_when_user_has_none(self):
        # 已有租户的用户：hint 不能伪造跨租户
        ctx = permission_service.resolve_permission_context(
            None, SimpleNamespace(id=1, is_superuser=False, tenant_id=2), tenant_hint=99
        )
        assert ctx.tenant_id == 2


# ═════════════════════════ Milvus 行与过滤拼接 ═════════════════════════════


class TestMilvusPermissionFields:
    def test_build_row_defaults_keep_legacy_semantics(self):
        from app.services import milvus_client

        row = milvus_client.build_row(
            kb_id=1, task_id="t", filename="f.pdf", media_type="document",
            content_kind="text", chunk_index=0, start_ms=0, end_ms=0, text="x",
        )
        assert row["tenant_id"] == 1 and row["owner_id"] == 0
        assert row["visibility"] == "PUBLIC_TENANT" and row["scope_id"] == 0

    def test_build_row_accepts_permission_tags(self):
        from app.services import milvus_client

        row = milvus_client.build_row(
            kb_id=1, task_id="t", filename="f.pdf", media_type="document",
            content_kind="text", chunk_index=0, start_ms=0, end_ms=0, text="x",
            tenant_id=2, owner_id=9, scope_id=5, visibility="SCOPE",
        )
        assert (row["tenant_id"], row["owner_id"], row["scope_id"], row["visibility"]) == (2, 9, 5, "SCOPE")

    def test_build_filter_appends_permission_preclause(self):
        from app.services import milvus_client

        expr = milvus_client.build_filter(
            kb_id=3, permission='tenant_id == 1 and (visibility == "PUBLIC_TENANT")'
        )
        assert expr.startswith("kb_id == 3")
        assert 'tenant_id == 1' in expr
        # 不传 permission 时表达式与旧口径一致
        assert "tenant_id" not in milvus_client.build_filter(kb_id=3)

    def test_chunk_permission_from_falls_back(self):
        tags = permission_service.chunk_permission_from(
            tenant_id=None, owner_id=None, scope_type=None,
            scope_id=None, visibility=None,
        )
        assert tags == {
            "tenant_id": 1, "owner_id": 0, "scope_type": "tenant",
            "scope_id": 0, "visibility": "PUBLIC_TENANT",
        }


# ═════════════════════════ 图谱打标与剪枝 ═════════════════════════════════





# ═════════════════════════ API 集成：租户隔离 ══════════════════════════════


def _api_env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        db.add(User(id=1, username="alice", hashed_password="x", tenant_id=1))
        db.add(User(id=2, username="bob", hashed_password="x", tenant_id=2))
        db.add(User(id=3, username="carol", hashed_password="x", tenant_id=1))
        db.add(OrgUnit(id=5, tenant_id=1, unit_type="class", name="2301班"))
        db.add(UserOrgUnit(user_id=3, org_unit_id=5))
        db.add(KnowledgeBase(id=1, name="公开库A", description="d", tenant_id=1,
                             visibility="PUBLIC_TENANT", owner_id=1))
        # owner 9 = 独立第三方（不属于任何测试用户），确保可见性只由 SCOPE 决定
        db.add(KnowledgeBase(id=2, name="班级库B", description="d", tenant_id=1,
                             visibility="SCOPE", scope_id=5, owner_id=9))
        db.add(KnowledgeBase(id=3, name="私有库C", description="d", tenant_id=1,
                             visibility="PRIVATE", owner_id=3))
        db.add(KnowledgeBase(id=4, name="租户2库", description="d", tenant_id=2,
                             visibility="PUBLIC_TENANT", owner_id=2))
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
    return SimpleNamespace(client=TestClient(app), state=state, session_factory=SessionFactory)


class TestKnowledgeApiIsolation:
    def test_tenant1_user_sees_only_tenant1_visible_kbs(self):
        env = _api_env()
        env.state["user_id"] = 1  # alice：无组织钥匙的普通用户
        items = env.client.get("/knowledge").json()["items"]
        names = {kb["name"] for kb in items}
        assert names == {"公开库A"}  # 班级库无钥匙、私有库非本人、租户2库跨租户

    def test_class_member_sees_scope_kb(self):
        env = _api_env()
        env.state["user_id"] = 3  # carol：2301班成员 + 私有库 owner
        items = env.client.get("/knowledge").json()["items"]
        names = {kb["name"] for kb in items}
        assert names == {"公开库A", "班级库B", "私有库C"}

    def test_cross_tenant_kb_hidden_as_404(self):
        env = _api_env()
        env.state["user_id"] = 1
        assert env.client.get("/knowledge/4").status_code == 404  # 租户2的库
        assert env.client.get("/knowledge/2").status_code == 404  # 无钥匙的 SCOPE 库

    def test_graph_endpoint_requires_kb_visibility(self):
        """整库图谱接口与其它知识库接口同一道闸：不可见一律 404。

        以前它只判「库是否存在」，任何登录用户换个 id 就能读到别人租户的课程图谱
        （任务级图谱接口一直是有校验的，只有整库这个漏了）。
        """
        env = _api_env()
        env.state["user_id"] = 1  # alice：可见 公开库A(1)，看不到班级库B(2)/私有库C(3)/租户2的库(4)
        assert env.client.get("/knowledge/2/graph").status_code == 404
        assert env.client.get("/knowledge/3/graph").status_code == 404
        assert env.client.get("/knowledge/4/graph").status_code == 404
        # 可见的那个库不该被权限挡住（图库连不上是 503，那是另一回事）
        assert env.client.get("/knowledge/1/graph").status_code != 404

    def test_graph_endpoint_requires_kb_visibility(self):
        """整库图谱接口与其它知识库接口同一道闸：不可见一律 404。

        以前它只判「库是否存在」，任何登录用户换个 id 就能读到别人租户的课程图谱
        （任务级图谱接口一直是有校验的，只有整库这个漏了）。
        """
        env = _api_env()
        env.state["user_id"] = 1  # alice：可见 公开库A(1)，看不到班级库B(2)/私有库C(3)/租户2的库(4)
        assert env.client.get("/knowledge/2/graph").status_code == 404
        assert env.client.get("/knowledge/3/graph").status_code == 404
        assert env.client.get("/knowledge/4/graph").status_code == 404
        # 可见的那个库不该被权限挡住（图库连不上是 503，那是另一回事）
        assert env.client.get("/knowledge/1/graph").status_code != 404

    def test_owner_can_manage_others_cannot(self):
        """可见但不可管 → 403；不可见 → 404（不暴露存在性，404 优先）。"""
        env = _api_env()
        # carol 改自己的私有库：owner 放行
        env.state["user_id"] = 3
        body = {"name": "私有库C", "description": "改名", "icon": None}
        assert env.client.put("/knowledge/3", json=body).status_code == 200
        # carol 对公开库A（alice 建）：PUBLIC 可见但 owner 不是她 → 403
        env.state["user_id"] = 3
        body_a = {"name": "公开库A", "description": "改名", "icon": None}
        assert env.client.put("/knowledge/1", json=body_a).status_code == 403
        # alice 对 carol 的私有库：不可见 → 404（而不是 403，防存在性泄露）
        env.state["user_id"] = 1
        assert env.client.put("/knowledge/3", json=body).status_code == 404

    def test_create_kb_gets_callers_tenant_and_owner(self, monkeypatch):
        env = _api_env()
        env.state["user_id"] = 3
        # 绕开向量模型必选校验（模型中心不在本测试范围）
        from app.services import knowledge_service

        monkeypatch.setattr(knowledge_service, "_validate_embedding_model",
                            lambda db, model_id, **kw: None)
        resp = env.client.post("/knowledge", json={
            "name": "新库", "description": "d", "embedding_model_id": None,
        })
        assert resp.status_code == 201
        with env.session_factory() as db:
            kb = db.scalar(select(KnowledgeBase).where(KnowledgeBase.name == "新库"))
            assert kb.tenant_id == 1 and kb.owner_id == 3
            assert kb.visibility == "PUBLIC_TENANT"  # 默认 = 旧行为

    def test_add_kb_owner_as_member_is_rejected(self):
        """创建者不该被加为成员。

        他对库有全部权限（has_kb_permission 里 owner_id 一票通过），加进来只会让
        成员列表多出一个「可改角色 / 可移除」的伪成员，而他的权限其实来自
        owner_id、跟这条记录毫无关系 —— 自相矛盾且误导。
        前端选人下拉已排除他，这里是后端防线（防直接调接口）。
        """
        env = _api_env()
        env.state["user_id"] = 1  # alice = 公开库A 的创建者（owner_id=1）
        resp = env.client.post(
            "/knowledge/1/members", json={"user_id": 1, "role": "editor"}
        )
        assert resp.status_code == 400
        assert "创建者" in resp.json()["detail"]

    def test_add_regular_member_still_works(self):
        """对照组：非创建者照常能加 —— 别把校验写宽了（挡住所有人才是 bug）。"""
        env = _api_env()
        from app.models.tenant import Role

        with env.session_factory() as db:
            db.add(Role(id=1, code="editor", name="可编辑", is_builtin=True, scope="kb"))
            db.commit()
        env.state["user_id"] = 1  # alice 管自己的库
        resp = env.client.post(
            "/knowledge/1/members", json={"user_id": 3, "role": "editor"}
        )
        assert resp.status_code == 201, resp.text

    def test_can_manage_flag_in_list_response(self):
        env = _api_env()
        env.state["user_id"] = 3
        items = env.client.get("/knowledge").json()["items"]
        flags = {kb["name"]: kb["can_manage"] for kb in items}
        assert flags["私有库C"] is True   # 本人
        assert flags["公开库A"] is False  # 他人公开库：可读不可管

    def test_upload_ignores_task_level_scope_form_args(self, tmp_path, monkeypatch):
        """上传接口**已无**任务级可见范围参数：传了也不生效，任务行保持「跟随知识库」。

        原先向导能逐批指定范围（可指定得比知识库更宽），该入口已移除。
        这里钉住"传了也落不到任务行"，防止以后误以为它还在、或把它当兼容入口。
        """
        from app.models.import_task import KnowledgeImportTask

        env = _api_env()
        # 库 1 的 owner（user 1）上传：非成员/普通成员按新权限模型只读（403）
        env.state["user_id"] = 1
        monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
        monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
        # .env 默认已切到真实 MinIO；本用例统一退回本地存储，避免上传打真实对象存储
        monkeypatch.setattr(settings, "STORAGE_TYPE", "local")
        from app.services.storage import reset_storage

        reset_storage()
        # 队列不可用会 503：直接打桩投递
        from app.api.v1.endpoints import knowledge as kr
        from types import SimpleNamespace as NS
        monkeypatch.setattr(kr, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        files = {"files": ("课程.pdf", b"%PDF-1.4 test", "application/pdf")}
        resp = env.client.post(
            "/knowledge/1/documents", files=files,
            data={"config": "{}", "visibility": "PRIVATE",
                  "scope_type": "class", "scope_id": "5"},
        )
        assert resp.status_code == 202, resp.text
        with env.session_factory() as db:
            task = db.scalar(select(KnowledgeImportTask).where(
                KnowledgeImportTask.kb_id == 1))
            # 三个范围字段一律不写 → 读取侧按「跟随知识库」处理
            assert task.visibility is None
            assert task.scope_id is None and task.scope_type is None
            assert task.tenant_id == 1 and task.owner_id == 1


def test_build_row_accepts_full_permission_dict_spread():
    """回归：chunk_permission_from 的五元组（含 scope_type）整体展开进
    build_row 不能报 TypeError——真实 PDF 导入曾因此失败。"""
    from app.services import milvus_client
    from app.services.permission_service import chunk_permission_from

    perm = chunk_permission_from(
        tenant_id=3, owner_id=9, scope_type="department",
        scope_id=5, visibility="SCOPE")
    row = milvus_client.build_row(
        kb_id=1, task_id="t", filename="大纲.pdf", media_type="document",
        content_kind="text", chunk_index=0, start_ms=0, end_ms=0, text="x",
        **perm)
    assert row["tenant_id"] == 3 and row["visibility"] == "SCOPE"
    assert "scope_type" not in row  # Milvus schema 无此字段
