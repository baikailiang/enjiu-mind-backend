"""知识库角色权限矩阵：各角色「登录后能做什么」的端到端验收。

**起因（真实反馈）**：把一个用户加成**只读**角色后，他确实删不掉、编辑不了
知识库，但点进知识库详情**仍然能导入知识** —— 只读角色不该有任何写入口。
（那个内置只读角色 `viewer` 已于 2026-10-13 下线：**「能不能读」由知识库的可见
范围表达，成员角色只表达「能写什么」**。所以「只读成员」在生产里只能写成
**只声明 `kb.read` 的自定义角色**，本文件就用它复现这一档。）

**排查结论**：上传接口的 `can_write_kb` 判定本身是对的、也真的生效了；漏的是**同一批
写动作里的其他入口**（按需生成产物、删除导入记录），以及前端按钮没跟权限字段对齐。
本文件把「角色 × 写动作」钉成矩阵，防止以后再出现「某个入口忘了判权限」。

矩阵（✓ 放行 / ✗ 403）：

| 角色                | 读 | 导入文档 | 生成产物 | 删他人导入记录 | 改库/删库/重建索引 |
| ------------------- | -- | -------- | -------- | -------------- | ------------------ |
| 所有者 owner        | ✓  | ✓        | ✓        | ✓              | ✓                  |
| 编辑者 editor       | ✓  | ✓        | ✓        | ✓              | ✗                  |
| 只读自定义角色      | ✓  | ✗        | ✗        | ✗（本人的可以）| ✗                  |
| 同租户非成员        | ✓  | ✗        | ✗        | ✗              | ✗                  |
| 超级管理员          | ✓  | ✓        | ✓        | ✓              | ✓                  |

注意「读」这一列**不由成员角色给出**：它来自知识库自己的可见性
（`PUBLIC_TENANT` / `SCOPE` / `PRIVATE`），本文件的库是 `PUBLIC_TENANT`，
所以同租户的人**是不是成员都读得到**（见 `test_same_tenant_...` 那几条）。

判定的语义划分（改代码前请先对齐这张表）：
- **能不能写内容** → `can_write_kb`（`kb.content.write`：owner / editor / 超管）
- **能不能管这个库** → `can_manage_kb`（`kb.manage`：owner / 超管）

两者都是「角色 → 权限码」的数据驱动判定，**角色本身**也已经是数据驱动：
`kb_write_role` 原样返回成员的角色 code（内置或本租户自定义），由
`role_permissions` 查它到底有哪些权限 —— 见
`test_custom_kb_role_grants_exactly_what_it_declares` 与它的只读对照。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import knowledge as knowledge_router
from app.core.config import settings
from app.db.base_class import Base
from app.models.import_task import KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.tenant import Grant, KbMember, Role, RolePermission, TenantMember
from app.models.user import User
from app.services import permission_service

KB_ID = 1
#: 他人（owner）上传的任务 —— 除 owner/超管外谁都不该删
TASK_OF_OWNER = "t_owner"
#: 只读成员自己上传的任务 —— 角色被降级后仍允许自己清理
TASK_OF_READER = "t_reader"

_KB_PERMS = {
    "owner": ("kb.read", "kb.content.write", "kb.manage"),
    "editor": ("kb.read", "kb.content.write"),
    # 只读档：生产里**没有内置只读角色** —— 能读由可见范围表达，「只读成员」
    # 只能是一个自定义角色（只声明 kb.read，别的什么都没有）。
    "kb_reader": ("kb.read",),
}


def _role_env(monkeypatch, tmp_path):
    """一个租户、一个公开知识库、五个角色身份 + 两条导入记录。"""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    Base.metadata.create_all(bind=engine)

    with SessionFactory() as db:
        for uid, name in (
            (1, "owner_user"), (2, "editor_user"), (3, "reader_user"), (4, "outsider"),
        ):
            db.add(User(id=uid, username=name, hashed_password="x", tenant_id=1))
        db.add(User(id=9, username="root", hashed_password="x", tenant_id=1,
                    is_superuser=True))

        # 内置 kb 角色 + 权限：真实库里这些是**数据**，所以测试也必须落到表里，
        # 否则测的是硬编码兜底（`_BUILTIN_ROLE_PERMISSIONS`）而不是真实判定路径。
        # 只读（`kb_reader`）是**自定义角色**（is_builtin=False + 本租户）——
        # 内置只读角色已下线，摆一个内置的只会测出一个生产里根本不存在的配置。
        for rid, code, name, builtin in ((1, "owner", "所有者", True),
                                         (2, "editor", "可编辑", True),
                                         (3, "kb_reader", "只读", False)):
            db.add(Role(id=rid, code=code, name=name, is_builtin=builtin, scope="kb",
                        tenant_id=None if builtin else 1))
            for perm in _KB_PERMS[code]:
                db.add(RolePermission(role_id=rid, permission_code=perm))

        db.add(KnowledgeBase(id=KB_ID, name="学术知识库", description="d", tenant_id=1,
                             visibility="PUBLIC_TENANT", owner_id=1))
        # 授权走新表 grants（旧表 kb_members 的对照见 TestLegacyKbMembersFallback）
        db.add(Grant(tenant_id=1, subject_type="user", subject_id=2, resource_type="kb",
                     resource_id=KB_ID, role_id=2, granted_by=1))   # editor
        db.add(Grant(tenant_id=1, subject_type="user", subject_id=3, resource_type="kb",
                     resource_id=KB_ID, role_id=3, granted_by=1))   # 只读（自定义角色）

        db.add(KnowledgeImportTask(
            task_id=TASK_OF_OWNER, batch_id="b1", kb_id=KB_ID, filename="他人上传.pdf",
            config="{}", status="success", image_paths_json="[]",
            tenant_id=1, owner_id=1,
        ))
        db.add(KnowledgeImportTask(
            task_id=TASK_OF_READER, batch_id="b1", kb_id=KB_ID, filename="只读成员上传.pdf",
            config="{}", status="success", image_paths_json="[]",
            tenant_id=1, owner_id=3,
        ))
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
            return permission_service.resolve_permission_context(
                db, db.get(User, state["user_id"])
            )

    app = FastAPI()
    app.include_router(knowledge_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx

    # 上传需要落盘 + 投递队列，这里全部挡掉，只留权限判定这一层
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
    monkeypatch.setattr(settings, "STORAGE_TYPE", "local")
    from app.services.storage import reset_storage

    reset_storage()
    monkeypatch.setattr(knowledge_router, "run_import_task",
                        SimpleNamespace(delay=lambda *a, **kw: SimpleNamespace()))
    monkeypatch.setattr(knowledge_router, "cleanup_deleted_task",
                        SimpleNamespace(delay=lambda *a, **kw: SimpleNamespace()))
    # 产物生成别真打大模型：缓存命中就立刻返回（权限判定在它之前）
    monkeypatch.setattr(
        knowledge_router.artifact_service, "read_cached",
        lambda task, kind: {"status": "built", "content": "已缓存"},
    )

    return SimpleNamespace(client=TestClient(app), state=state,
                           session_factory=SessionFactory)


# ── 各写动作的调用封装：统一返回 status_code ────────────────────────────────

def _import_documents(env) -> int:
    files = {"files": ("课程.pdf", b"%PDF-1.4 test", "application/pdf")}
    return env.client.post(
        f"/knowledge/{KB_ID}/documents", files=files, data={"config": "{}"}
    ).status_code


def _generate_artifact(env, task_id: str = TASK_OF_OWNER) -> int:
    return env.client.post(
        f"/knowledge/{KB_ID}/import-tasks/{task_id}/artifacts/summary"
    ).status_code


def _delete_import_task(env, task_id: str = TASK_OF_OWNER) -> int:
    return env.client.delete(
        f"/knowledge/{KB_ID}/import-tasks/{task_id}"
    ).status_code


def _update_kb(env) -> int:
    return env.client.put(
        f"/knowledge/{KB_ID}", json={"name": "学术知识库", "description": "改名"}
    ).status_code


def _delete_kb(env) -> int:
    return env.client.delete(f"/knowledge/{KB_ID}").status_code


def _reindex_kb(env) -> int:
    return env.client.post(f"/knowledge/{KB_ID}/reindex").status_code


#: role → (user_id, 导入, 生成产物, 删他人记录, 管理库)
_WRITE_MATRIX = [
    ("owner", 1, True, True, True, True),
    ("editor", 2, True, True, True, False),
    ("kb_reader", 3, False, False, False, False),
    ("outsider", 4, False, False, False, False),
    ("superuser", 9, True, True, True, True),
]


class TestKbRoleWriteMatrix:
    """角色 × 写动作：一次跑完，失败信息直接点名「哪个角色漏了哪个动作」。"""

    @pytest.mark.parametrize(
        "role,uid,can_import,can_generate,can_delete_other,can_manage",
        _WRITE_MATRIX,
        ids=[row[0] for row in _WRITE_MATRIX],
    )
    def test_write_matrix(self, role, uid, can_import, can_generate, can_delete_other,
                          can_manage, monkeypatch, tmp_path):
        env = _role_env(monkeypatch, tmp_path)
        env.state["user_id"] = uid

        got = _import_documents(env)
        assert (got in (200, 202)) is can_import, f"{role}：导入文档得到 {got}"

        got = _generate_artifact(env)
        assert (got == 200) is can_generate, f"{role}：生成产物得到 {got}"

        got = _delete_import_task(env)
        assert (got == 204) is can_delete_other, f"{role}：删除他人导入记录得到 {got}"

        got = _update_kb(env)
        assert (got == 200) is can_manage, f"{role}：编辑知识库得到 {got}"

        # 重建索引先判权限（403），权限过了才轮到「向量模型缺失」（400）
        got = _reindex_kb(env)
        assert (got != 403) is can_manage, f"{role}：重建索引得到 {got}"

    @pytest.mark.parametrize("role,uid,_,_a,_b,can_manage", _WRITE_MATRIX,
                             ids=[row[0] for row in _WRITE_MATRIX])
    def test_delete_kb_matches_manage(self, role, uid, _, _a, _b, can_manage,
                                      monkeypatch, tmp_path):
        env = _role_env(monkeypatch, tmp_path)
        env.state["user_id"] = uid
        got = _delete_kb(env)
        assert (got == 204) is can_manage, f"{role}：删除知识库得到 {got}"

    def test_readonly_member_sees_no_write_flags_but_can_read(self, monkeypatch, tmp_path):
        """前端按钮的显隐依据：只读成员两个标志都为假，但库本身看得见。

        「看得见」这一半不是角色给的 —— 是本库 `PUBLIC_TENANT` 的可见范围给的，
        所以哪怕他不是成员（见下一条）也读得到。
        """
        env = _role_env(monkeypatch, tmp_path)
        env.state["user_id"] = 3
        resp = env.client.get(f"/knowledge/{KB_ID}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["can_manage"] is False
        assert body["can_write"] is False

    def test_editor_can_write_but_cannot_manage(self, monkeypatch, tmp_path):
        """编辑者能写内容、不能管库 —— 两个标志必须分开（曾用同一个字段导致误藏入口）。"""
        env = _role_env(monkeypatch, tmp_path)
        env.state["user_id"] = 2
        body = env.client.get(f"/knowledge/{KB_ID}").json()
        assert body["can_write"] is True
        assert body["can_manage"] is False

    def test_readonly_member_can_still_delete_own_upload(self, monkeypatch, tmp_path):
        """角色被降级成只读后，自己当初传的记录还留着入口 —— 不株连存量。"""
        env = _role_env(monkeypatch, tmp_path)
        env.state["user_id"] = 3
        assert _delete_import_task(env, TASK_OF_READER) == 204
        # 他人的记录仍然删不掉
        assert _delete_import_task(env, TASK_OF_OWNER) == 403

    def test_custom_kb_role_grants_exactly_what_it_declares(self, monkeypatch, tmp_path):
        """自定义 kb 角色按它声明的权限生效（不再「授了等于没授」）。

        历史缺陷：`kb_write_role` 只把成员归一成写死的两个字面量（当时的 editor /
        viewer）—— `grants` 里存自定义 code（如 `kb_curator`）时两边都不匹配，直接
        返回 `None`，等同于非成员。表现就是「接口授角色返回 201、成员列表也显示这个
        角色，实际却零权限」。现在角色 code 原样透传给 `role_permissions` 查表，
        判定彻底数据驱动（那两个字面量也已换成"查表 + 本租户"）。

        下一条用例是对照：只声明 kb.read 的自定义角色仍然纯只读 ——
        证明这是「按声明放行」，不是「授了自定义角色就全开」。
        """
        env = _role_env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.add(Role(id=8, code="kb_curator", name="库管理员", is_builtin=False,
                        scope="kb", tenant_id=1))
            for perm in ("kb.read", "kb.content.write", "kb.manage"):
                db.add(RolePermission(role_id=8, permission_code=perm))
            db.add(Grant(tenant_id=1, subject_type="user", subject_id=4,
                         resource_type="kb", resource_id=KB_ID, role_id=8,
                         granted_by=1))
            db.commit()

        env.state["user_id"] = 4  # outsider 被授了自定义「库管理员」角色
        body = env.client.get(f"/knowledge/{KB_ID}").json()
        assert body["can_write"] is True and body["can_manage"] is True
        assert _import_documents(env) in (200, 202)
        assert _generate_artifact(env) == 200
        assert _update_kb(env) == 200
        assert _delete_kb(env) == 204

    def test_custom_kb_role_readonly_declaration_stays_readonly(self, monkeypatch, tmp_path):
        """对照：自定义角色只声明 `kb.read` 时，它的持有者依旧只能读。"""
        env = _role_env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.add(Role(id=9, code="kb_auditor", name="库审计员", is_builtin=False,
                        scope="kb", tenant_id=1))
            db.add(RolePermission(role_id=9, permission_code="kb.read"))
            db.add(Grant(tenant_id=1, subject_type="user", subject_id=4,
                         resource_type="kb", resource_id=KB_ID, role_id=9,
                         granted_by=1))
            db.commit()

        env.state["user_id"] = 4
        body = env.client.get(f"/knowledge/{KB_ID}").json()
        assert body["can_write"] is False and body["can_manage"] is False
        assert _import_documents(env) == 403
        assert _update_kb(env) == 403


class TestOwnerlessKbTakeover:
    """无主知识库（`owner_id` 为空）必须仍有一条可治理路径。

    背景（真实反馈）：把一个成员删掉之后，他建的知识库 `owner_id` 被置空，结果
    「**自己创建的库突然不能导入知识了**」—— 而且加成员同样要 `can_manage_kb`，
    组织里没人能把它救回来，资源被永久锁死。

    两道防线一起修：
    ① 源头：删除成员改为**转交**所有权（见 test_delete_user_kb_ownership.py）；
    ② 存量：判定层对无主库兜底给「本组织所有者 / 管理员」，让历史孤儿库可被接管。

    兜底**只对无主库生效**，有主的库不会因为「我是组织管理员」就被放行。
    """

    @staticmethod
    def _make_ownerless(env) -> None:
        with env.session_factory() as db:
            db.query(KnowledgeBase).filter(KnowledgeBase.id == KB_ID).update(
                {"owner_id": None}
            )
            db.commit()

    @staticmethod
    def _join_tenant(env, user_id: int, role: str) -> None:
        with env.session_factory() as db:
            db.add(TenantMember(tenant_id=1, user_id=user_id, role=role))
            db.commit()

    def test_plain_tenant_member_cannot_take_over(self, monkeypatch, tmp_path):
        """安全边界：普通成员不能因为「这个库无主」就白拿写权限。"""
        env = _role_env(monkeypatch, tmp_path)
        self._make_ownerless(env)
        self._join_tenant(env, 4, "member")
        env.state["user_id"] = 4  # outsider：本组织普通成员，库上没有任何授权
        body = env.client.get(f"/knowledge/{KB_ID}").json()
        assert body["can_write"] is False and body["can_manage"] is False
        assert _import_documents(env) == 403
        assert _generate_artifact(env) == 403
        assert _update_kb(env) == 403
        assert _delete_import_task(env) == 403

    @pytest.mark.parametrize("role", ["owner", "admin"])
    def test_tenant_governor_can_take_over(self, role, monkeypatch, tmp_path):
        """本组织所有者 / 管理员能接管无主库：导入、生成产物、改名都放行。

        这条路径也是「自救」：接管者随后就能用成员管理把原创建人加回 editor，
        让对方重新能导入 —— 死锁因此可解。
        """
        env = _role_env(monkeypatch, tmp_path)
        self._make_ownerless(env)
        self._join_tenant(env, 4, role)
        env.state["user_id"] = 4
        body = env.client.get(f"/knowledge/{KB_ID}").json()
        assert body["can_write"] is True and body["can_manage"] is True
        assert _import_documents(env) in (200, 202)
        assert _generate_artifact(env) == 200
        assert _update_kb(env) == 200
        # 接管者能加成员 → 原创建人可以重新拿到写权限
        assert env.client.get(f"/knowledge/{KB_ID}/members").status_code == 200

    def test_owned_kb_is_not_taken_over(self, monkeypatch, tmp_path):
        """回归：库有主时兜底不生效 —— 组织管理员不能替别人管他的库。"""
        env = _role_env(monkeypatch, tmp_path)
        self._join_tenant(env, 4, "admin")
        env.state["user_id"] = 4  # 库 1 的 owner 是 user 1
        assert _update_kb(env) == 403
        assert _import_documents(env) == 403
        assert env.client.get(f"/knowledge/{KB_ID}/members").status_code == 403

    def test_ownerless_kb_still_honors_member_grant(self, monkeypatch, tmp_path):
        """无主库上原有的成员授权继续有效（兜底不是替代，是补充）。"""
        env = _role_env(monkeypatch, tmp_path)
        self._make_ownerless(env)
        env.state["user_id"] = 2  # editor 授权
        assert _import_documents(env) in (200, 202)
        env.state["user_id"] = 3  # 只读授权
        assert _import_documents(env) == 403


class TestLegacyKbMembersFallback:
    """过渡期两表 union：只写了旧表 kb_members 的授权同样生效（判定失败方向必须朝不放权）。"""

    def test_legacy_kb_members_readonly_role_stays_readonly(self, monkeypatch, tmp_path):
        """旧表里挂的只读角色同样只能读 —— 不因为「走的是旧表」就放权。"""
        env = _role_env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            # 先清掉 grants 里的授权，只留旧表这一条
            db.query(Grant).filter(Grant.subject_id == 3, Grant.resource_id == KB_ID).delete()
            db.add(KbMember(kb_id=KB_ID, user_id=3, role="kb_reader"))
            db.commit()

        env.state["user_id"] = 3
        assert _import_documents(env) == 403
        assert _generate_artifact(env) == 403
        assert _delete_import_task(env, TASK_OF_OWNER) == 403

    def test_legacy_kb_members_editor_can_write(self, monkeypatch, tmp_path):
        env = _role_env(monkeypatch, tmp_path)
        with env.session_factory() as db:
            db.query(Grant).filter(Grant.subject_id == 2, Grant.resource_id == KB_ID).delete()
            db.add(KbMember(kb_id=KB_ID, user_id=2, role="editor"))
            db.commit()

        env.state["user_id"] = 2
        assert _import_documents(env) in (200, 202)
        assert _generate_artifact(env) == 200
        assert _delete_import_task(env, TASK_OF_OWNER) == 204
        assert _update_kb(env) == 403
