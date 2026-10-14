"""任务级可见性 / SCOPE 库 owner / 跨租户重名 —— 三处越权与语义缺陷的回归。

起因（只读审计发现，均已实测复现）：

1. **任务级 PRIVATE 可见性未强制**：`knowledge._task_or_404` 只判「任务属于本
   租户 + （本人上传 或 知识库可见）」，完全不看任务行自带的 `visibility` /
   `scope_id`。于是同租户非 owner 能列出他人 PRIVATE 任务、读结果详情、下载
   原始文件（公开库里的「仅自己可见」文档形同虚设）。
2. **SCOPE 库 owner 被误判不可见**：`permission_service.can_read_row` 的 SCOPE
   分支只判 `scope_id in org_scopes`、漏了 owner，导致 owner 建了 SCOPE 库后
   自己反而读不到（详情 / 统计 / 成员 / 删库全部 404）。
3. **跨租户重名校验泄露**：`knowledge_service.get_by_name` 不带 tenant 过滤，
   admin 建一个与他租户同名的库会被 409 挡住，还能枚举别的组织有没有某名字的库。

每条用例的 docstring 写明修复前的表现，防止被「优化」回去。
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
from app.models.import_task import KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.tenant import OrgUnit, UserOrgUnit
from app.models.user import User
from app.services import knowledge_service, permission_service

# 用户
ALICE = 1   # tenant1，公开库(1) 与 SCOPE 库(2) 的 owner
BOB = 2     # tenant1，无组织钥匙的普通用户（非 owner）
CAROL = 3   # tenant1，2301 班成员（持有 scope 5 的钥匙）
ROOT = 9    # tenant1，超级管理员
EVE = 6     # tenant5，另一个租户

KB_PUBLIC = 1     # tenant1 公开库，owner_id=ALICE
KB_SCOPE = 2      # tenant1 SCOPE 库，scope_id=5，owner_id=ALICE
KB_OTHER_TENANT = 10  # tenant5 公开库，name="客服知识库"

SCOPE_ID = 5

# kb 1 里的任务
TASK_PRIVATE = "t_private"          # PRIVATE，owner=ALICE
TASK_PUBLIC = "t_public"            # PUBLIC_TENANT，owner=ALICE
TASK_NULL = "t_null"               # visibility=None，跟随库级（公开）
TASK_SCOPE = "t_scope"             # SCOPE，scope_id=5，owner=ALICE
TASK_BOB_PRIVATE = "t_bob_private"  # PRIVATE，owner=BOB


def _env(monkeypatch, tmp_path):
    """一个库 + 四种任务可见性 + 两个租户的用户。"""
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
    monkeypatch.setattr(settings, "STORAGE_TYPE", "local")

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    Base.metadata.create_all(bind=engine)

    # 原始文件落盘：让「可见任务下载成功(200) / 不可见任务 404」能真正区分开，
    # 否则文件不存在也会 404，测试就失去了鉴别力。
    src_private = tmp_path / "alice_private.docx"
    src_private.write_bytes(b"alice private doc")
    src_bob = tmp_path / "bob_private.docx"
    src_bob.write_bytes(b"bob private doc")

    with SessionFactory() as db:
        for uid, name, tid in ((ALICE, "alice", 1), (BOB, "bob", 1),
                               (CAROL, "carol", 1), (EVE, "eve", 5)):
            db.add(User(id=uid, username=name, hashed_password="x", tenant_id=tid))
        db.add(User(id=ROOT, username="root", hashed_password="x", tenant_id=1,
                    is_superuser=True))
        db.add(OrgUnit(id=SCOPE_ID, tenant_id=1, unit_type="class", name="2301班"))
        db.add(UserOrgUnit(user_id=CAROL, org_unit_id=SCOPE_ID))

        db.add(KnowledgeBase(id=KB_PUBLIC, name="公开库", description="d", tenant_id=1,
                             visibility="PUBLIC_TENANT", owner_id=ALICE))
        # SCOPE 库 owner 是 ALICE，但 ALICE 没有任何组织钥匙 —— 修复前她读不到自己的库
        db.add(KnowledgeBase(id=KB_SCOPE, name="班级库", description="d", tenant_id=1,
                             visibility="SCOPE", scope_id=SCOPE_ID, owner_id=ALICE))
        db.add(KnowledgeBase(id=KB_OTHER_TENANT, name="客服知识库", description="d",
                             tenant_id=5, visibility="PUBLIC_TENANT", owner_id=EVE))

        def task(task_id, *, visibility, owner_id, scope_id=None, source_path=None):
            db.add(KnowledgeImportTask(
                task_id=task_id, batch_id="b1", kb_id=KB_PUBLIC,
                filename=f"{task_id}.docx", config="{}", status="success",
                image_paths_json="[]", tenant_id=1, owner_id=owner_id,
                visibility=visibility, scope_id=scope_id,
                source_path=str(source_path) if source_path else "",
            ))

        task(TASK_PRIVATE, visibility="PRIVATE", owner_id=ALICE,
             source_path=src_private)
        task(TASK_PUBLIC, visibility="PUBLIC_TENANT", owner_id=ALICE)
        task(TASK_NULL, visibility=None, owner_id=ALICE)
        task(TASK_SCOPE, visibility="SCOPE", owner_id=ALICE, scope_id=SCOPE_ID)
        task(TASK_BOB_PRIVATE, visibility="PRIVATE", owner_id=BOB,
             source_path=src_bob)
        db.commit()

    state = {"user_id": ALICE}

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
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state,
                           session_factory=SessionFactory)


# ── 调用封装：每个动作只返回 status_code ────────────────────────────────────

def _result(env, uid, task_id):
    env.state["user_id"] = uid
    return env.client.get(f"/knowledge/{KB_PUBLIC}/import-tasks/{task_id}/result").status_code


def _source(env, uid, task_id):
    env.state["user_id"] = uid
    return env.client.get(
        f"/knowledge/{KB_PUBLIC}/import-tasks/{task_id}/result/source"
    ).status_code


def _task_ids(env, uid):
    env.state["user_id"] = uid
    body = env.client.get(f"/knowledge/{KB_PUBLIC}/import-tasks").json()
    return {t["task_id"] for t in body["items"]}


class TestTaskLevelVisibility:
    """修复 1：任务自带 visibility / scope_id 时必须以任务为准。"""

    def test_non_owner_cannot_read_others_private_result(self, monkeypatch, tmp_path):
        """修复前：`_task_or_404` 不看任务 visibility，同租户任何人都能读结果详情。"""
        env = _env(monkeypatch, tmp_path)
        assert _result(env, BOB, TASK_PRIVATE) == 404

    def test_non_owner_cannot_download_others_private_source(self, monkeypatch, tmp_path):
        """修复前：能直接下载到他人 PRIVATE 任务的原始文件（真实泄露）。"""
        env = _env(monkeypatch, tmp_path)
        assert _source(env, BOB, TASK_PRIVATE) == 404

    def test_owner_can_read_and_download_own_private(self, monkeypatch, tmp_path):
        """对照：本人读自己的 PRIVATE 任务照常放行（别把校验写宽成挡住所有人）。"""
        env = _env(monkeypatch, tmp_path)
        assert _result(env, ALICE, TASK_PRIVATE) == 200
        assert _source(env, ALICE, TASK_PRIVATE) == 200

    def test_uploader_can_read_own_private_regardless_of_kb(self, monkeypatch, tmp_path):
        """BOB 自己的 PRIVATE 任务：即便他不是库 owner 也应可读。"""
        env = _env(monkeypatch, tmp_path)
        assert _result(env, BOB, TASK_BOB_PRIVATE) == 200
        assert _source(env, BOB, TASK_BOB_PRIVATE) == 200

    def test_private_task_hidden_from_list(self, monkeypatch, tmp_path):
        """修复前：库可见时列表不加任务级过滤，PRIVATE 任务照列（文件名/元数据泄露）。"""
        env = _env(monkeypatch, tmp_path)
        ids = _task_ids(env, BOB)
        assert TASK_PRIVATE not in ids
        # 跟随库级的公开任务与显式公开任务照常出现
        assert {TASK_PUBLIC, TASK_NULL, TASK_BOB_PRIVATE} <= ids

    def test_null_tag_follows_kb_visibility(self, monkeypatch, tmp_path):
        """无任务级标签（visibility=None）时跟随库级：公开库 → 同租户可见。"""
        env = _env(monkeypatch, tmp_path)
        assert _result(env, BOB, TASK_NULL) == 200

    def test_public_task_visible_to_tenant(self, monkeypatch, tmp_path):
        """显式 PUBLIC_TENANT 的任务 → 同租户可见。"""
        env = _env(monkeypatch, tmp_path)
        assert _result(env, BOB, TASK_PUBLIC) == 200

    def test_scope_task_requires_scope_key(self, monkeypatch, tmp_path):
        """SCOPE 任务：有对应组织钥匙才可见，否则 404。"""
        env = _env(monkeypatch, tmp_path)
        assert _result(env, BOB, TASK_SCOPE) == 404       # 无钥匙
        assert _result(env, CAROL, TASK_SCOPE) == 200     # 2301 班成员

    def test_scope_task_hidden_from_non_member_list(self, monkeypatch, tmp_path):
        """列表同样要按任务级 SCOPE 过滤：非成员看不到该任务。"""
        env = _env(monkeypatch, tmp_path)
        assert TASK_SCOPE not in _task_ids(env, BOB)
        assert TASK_SCOPE in _task_ids(env, CAROL)

    def test_superuser_sees_private_task(self, monkeypatch, tmp_path):
        """超管本租户内全可见（跨租户仍不可见，租户判定在最前）。"""
        env = _env(monkeypatch, tmp_path)
        assert _result(env, ROOT, TASK_PRIVATE) == 200


class TestScopeKbOwnerVisibility:
    """修复 2：SCOPE 库的 owner 必须能读自己的库。"""

    def test_scope_kb_owner_can_read_detail(self, monkeypatch, tmp_path):
        """修复前：owner 建了 SCOPE 库后自己读详情 404（can_read_row 漏了 owner）。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = ALICE
        assert env.client.get(f"/knowledge/{KB_SCOPE}").status_code == 200

    def test_scope_kb_owner_can_read_stats_and_members(self, monkeypatch, tmp_path):
        """库详情之外的统计 / 成员端点同样不再 404。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = ALICE
        assert env.client.get(f"/knowledge/{KB_SCOPE}/stats").status_code == 200
        assert env.client.get(f"/knowledge/{KB_SCOPE}/members").status_code == 200

    def test_scope_kb_owner_can_delete(self, monkeypatch, tmp_path):
        """连删库都能做了（修复前只能走 DB 软删）。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = ALICE
        assert env.client.delete(f"/knowledge/{KB_SCOPE}").status_code == 204

    def test_scope_kb_not_visible_to_non_owner(self, monkeypatch, tmp_path):
        """对照：无组织钥匙的非 owner 仍读不到（SCOPE 限制别人的语义不变）。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = BOB
        assert env.client.get(f"/knowledge/{KB_SCOPE}").status_code == 404


class TestCrossTenantNameDuplicate:
    """修复 3：重名校验必须限定在本租户内。"""

    def test_same_name_in_other_tenant_is_allowed(self, monkeypatch, tmp_path):
        """修复前：tenant1 建「客服知识库」（tenant5 已有同名）会被 409 挡住。"""
        env = _env(monkeypatch, tmp_path)
        monkeypatch.setattr(knowledge_service, "_validate_embedding_model",
                            lambda db, model_id, **kw: None)
        env.state["user_id"] = ALICE
        resp = env.client.post("/knowledge", json={
            "name": "客服知识库", "description": "d", "embedding_model_id": None,
        })
        assert resp.status_code == 201, resp.text

    def test_same_name_in_same_tenant_is_rejected(self, monkeypatch, tmp_path):
        """对照：本租户内重名仍然 409（校验没被写宽）。"""
        env = _env(monkeypatch, tmp_path)
        monkeypatch.setattr(knowledge_service, "_validate_embedding_model",
                            lambda db, model_id, **kw: None)
        env.state["user_id"] = ALICE
        body = {"name": "公开库", "description": "d", "embedding_model_id": None}
        assert env.client.post("/knowledge", json=body).status_code == 409

    def test_rename_to_own_name_not_blocked(self, monkeypatch, tmp_path):
        """改名场景：自己不能被自己挡住（exclude_id 语义不变）。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = ALICE
        resp = env.client.put(f"/knowledge/{KB_PUBLIC}", json={
            "name": "公开库", "description": "改描述", "icon": None,
        })
        assert resp.status_code == 200, resp.text


# ══════════ 可见范围：建库时可设，**建库后不可修改**（2026-10-14） ═════════════
#
# 背景：可见性一度可以在编辑里改（2026-10-13 补的入口）。但向量 / 图谱的权限标签
# 是**导入那一刻的快照**（`import_task_service._task_chunk_permission`），检索侧用的
# 就是这些标签 —— 把库改窄**收不回**已经入库的内容，表现是"我明明改成仅自己了，
# 同租户别人在智能问答里还搜得到"。要真收回得重写存量向量（动 Milvus）。
#
# 所以改成**入口上就不给改**：`KnowledgeBaseUpdate` 里没有这三个字段，端点也不再
# 归一化 / 校验它们（传了会被忽略）。这里钉住三件事：
#
#   1. PUT 带 visibility / scope 三件套 → **一律不生效**；
#   2. 非管理者 PUT 仍 403（管理权判定没被放宽）；
#   3. 建库时**照旧能设**（别把创建入口一起误伤）。


class TestKbVisibilityImmutable:
    def _put(self, env, uid, **extra):
        env.state["user_id"] = uid
        return env.client.put(
            f"/knowledge/{KB_PUBLIC}",
            json={"name": "公开库", "description": "d", **extra},
        )

    def _visibility_of(self, env):
        with env.session_factory() as db:
            kb = db.get(KnowledgeBase, KB_PUBLIC)
            return kb.visibility, kb.scope_id, kb.scope_type

    def test_put_cannot_change_visibility(self, monkeypatch, tmp_path):
        """修复前：传了三件套 → 整组生效（"改成仅自己"真的会挡住同租户他人）。
        现在建库后不可改：传了也被忽略，可见范围一动不动。"""
        env = _env(monkeypatch, tmp_path)
        for extra in (
            {"visibility": "PRIVATE"},
            {"visibility": "SCOPE", "scope_type": "class", "scope_id": SCOPE_ID},
            {"visibility": "PUBLIC_TENANT", "scope_type": None, "scope_id": None},
        ):
            resp = self._put(env, ALICE, **extra)
            assert resp.status_code == 200, resp.text
            assert self._visibility_of(env) == ("PUBLIC_TENANT", None, None), (
                f"PUT 不该改动可见范围，却因 {extra} 变了"
            )

    def test_renaming_still_works(self, monkeypatch, tmp_path):
        """别把编辑本身砍掉：改名 / 改描述照旧。"""
        env = _env(monkeypatch, tmp_path)
        env.state["user_id"] = ALICE
        resp = env.client.put(
            f"/knowledge/{KB_PUBLIC}",
            json={"name": "改过的名字", "description": "改过的描述"},
        )
        assert resp.status_code == 200, resp.text
        with env.session_factory() as db:
            kb = db.get(KnowledgeBase, KB_PUBLIC)
            assert (kb.name, kb.description) == ("改过的名字", "改过的描述")

    def test_non_manager_still_forbidden(self, monkeypatch, tmp_path):
        env = _env(monkeypatch, tmp_path)
        assert self._put(env, BOB, visibility="PRIVATE").status_code == 403
        assert self._visibility_of(env)[0] == "PUBLIC_TENANT"

    def test_create_still_sets_visibility(self, monkeypatch, tmp_path):
        """建库入口没被误伤：创建时仍能选定可见范围，且真的落库。"""
        env = _env(monkeypatch, tmp_path)
        monkeypatch.setattr(knowledge_service, "_validate_embedding_model",
                            lambda db, model_id, **kw: None)
        env.state["user_id"] = ALICE
        resp = env.client.post("/knowledge", json={
            "name": "私有新库", "description": "d", "embedding_model_id": None,
            "visibility": "PRIVATE",
        })
        assert resp.status_code == 201, resp.text
        with env.session_factory() as db:
            rows = db.scalars(
                select(KnowledgeBase).where(KnowledgeBase.name == "私有新库")
            ).all()
            assert len(rows) == 1 and rows[0].visibility == "PRIVATE"


# ══════════ 成员必须是「可见范围内」的人（2026-10-14） ═══════════════════════
#
# 模型：**可见范围决定"谁能看到"，成员角色决定"谁能操作"**。
# 所以「可见范围」就是协作边界 —— 给一个看不到这个库的人授成员角色，他的写权限
# 永远用不上（读判定不看成员表，而所有写接口第一步都是 `_kb_or_404`，他连库详情
# 都 404）。修复前 `add_kb_member` 只校验「同租户」，可以把范围外的人加进名单，
# 名单上挂着一个"看起来有权限、实际什么都做不了"的人。


class TestKbMemberMustBeVisible:
    @staticmethod
    def _seed_kb_roles(env):
        """`add_kb_member` 会查 `roles` 表校验角色，而这份夹具原本没有成员用例、
        表是空的 —— 由本类自己种上，不动共享的 `_env`。"""
        from app.models.tenant import Role, RolePermission

        with env.session_factory() as db:
            for rid, code, name, perms in (
                (1, "owner", "所有者", ("kb.read", "kb.content.write", "kb.manage")),
                (2, "editor", "可编辑", ("kb.read", "kb.content.write")),
            ):
                db.add(Role(id=rid, code=code, name=name, is_builtin=True, scope="kb"))
                for perm in perms:
                    db.add(RolePermission(role_id=rid, permission_code=perm))
            db.commit()

    def _add_member(self, env, kb_id, actor, target, role="editor"):
        env.state["user_id"] = actor
        return env.client.post(f"/knowledge/{kb_id}/members",
                               json={"user_id": target, "role": role})

    def _member_ids(self, env, kb_id):
        with env.session_factory() as db:
            from app.models.tenant import KbMember

            return sorted(
                int(r.user_id) for r in db.scalars(
                    select(KbMember).where(KbMember.kb_id == kb_id)
                ).all()
            )

    def test_out_of_scope_user_cannot_be_added(self, monkeypatch, tmp_path):
        """SCOPE 库：没有该组织钥匙的人读不到 → 加不了（且名单没被写进去）。"""
        env = _env(monkeypatch, tmp_path)
        self._seed_kb_roles(env)
        resp = self._add_member(env, KB_SCOPE, ALICE, BOB)
        assert resp.status_code == 400, resp.text
        assert "可见范围" in resp.json()["detail"]
        assert self._member_ids(env, KB_SCOPE) == []

    def test_in_scope_user_can_be_added(self, monkeypatch, tmp_path):
        """对照：持有该组织钥匙的人读得到 → 正常加进来。"""
        env = _env(monkeypatch, tmp_path)
        self._seed_kb_roles(env)
        resp = self._add_member(env, KB_SCOPE, ALICE, CAROL)
        assert resp.status_code == 201, resp.text
        assert self._member_ids(env, KB_SCOPE) == [CAROL]

    def test_public_kb_still_accepts_same_tenant_member(self, monkeypatch, tmp_path):
        """公开库：同租户人人在范围内 —— 行为不变（没把普通场景改坏）。"""
        env = _env(monkeypatch, tmp_path)
        self._seed_kb_roles(env)
        assert self._add_member(env, KB_PUBLIC, ALICE, BOB).status_code == 201

    def test_private_kb_cannot_have_members(self, monkeypatch, tmp_path):
        """PRIVATE 库：只有创建者能读，而创建者不需要被添加 → 加不了任何成员。

        这不是特例规则，是「成员必须能读」的自然结果：「仅自己可见」的库
        本来就没有协作面。
        """
        env = _env(monkeypatch, tmp_path)
        self._seed_kb_roles(env)
        with env.session_factory() as db:
            db.add(KnowledgeBase(id=99, name="仅自己库", description="d", tenant_id=1,
                                 visibility="PRIVATE", owner_id=ALICE))
            db.commit()
        for target in (BOB, CAROL):
            resp = self._add_member(env, 99, ALICE, target)
            assert resp.status_code == 400, resp.text
            assert "可见范围" in resp.json()["detail"]
        assert self._member_ids(env, 99) == []



