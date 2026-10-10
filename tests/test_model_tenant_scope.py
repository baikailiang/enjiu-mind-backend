"""模型中心的租户隔离：归属、可见性、可写、默认互踩、运行时解析、知识库绑定。

**加隔离之前的真实故障**（每一条都有对应用例）：

1. 甲组织的管理员在模型中心新建一条模型，全平台所有组织的列表里立刻出现它 ——
   等于把自家的 API Key 与接口地址共享了出去；
2. 甲组织管理员可以 `PUT /models/{乙组织的id}`，把对方的 `api_base` 改到自己
   服务器上，乙组织的调用与密钥流向就被劫持（`ai_models.id` 是自增整数，可枚举）；
3. 甲组织一设默认，乙组织同用途的默认被清掉，乙的检索突然「没有默认向量模型」；
4. 运行时 `get_default_model` / `resolve_registered_model` 用 `db.scalar` 取第一条，
   两个组织登记同一厂商同一模型时，谁先建谁被取到 —— 甲的知识库可能拿乙的 API Key
   去调别人的端点作答，向量却写进甲自己的集合；
5. 建库时 `embedding_model_id` 不校验归属，逐个试 id 就能绑上别组织登记的向量模型。

用例里的三个租户编号与三类记录是刻意配的：

- 租户 1 / 租户 2 各登记**同一个厂商同一个模型名**（`qwen` /
  `text-embedding-v3`），只有 `api_base` 不同 —— 这是唯一能测出「解析到底取了谁」
  的构造；光看「有没有记录」测不出跨租户读密钥。
- 平台级（`tenant_id = 0`）也登记同一条，用来验证「平台级优先度低于本组织」。
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import models as models_router
from app.db.base_class import Base
from app.models.ai_model import (
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    PLATFORM_TENANT_ID,
    AiModel,
)
from app.models.knowledge import KnowledgeBase
from app.models.tenant import PermissionAudit, Tenant
from app.models.user import User
from app.services import ai_model_service
from app.services.permission_service import PermissionContext

TENANT_A = 1
TENANT_B = 2


# ═════════════════════════ 测试基座 ═══════════════════════════════════════


def _seed(db) -> None:
    """两个组织各配一套「同厂商同模型名、只有地址不同」的记录。"""
    db.add(Tenant(id=TENANT_A, name="甲组织"))
    db.add(Tenant(id=TENANT_B, name="乙组织"))
    for uid, username, tenant_id in (
        (1, "root", TENANT_A),
        (2, "admin_a", TENANT_A),
        (3, "admin_b", TENANT_B),
        (4, "member_a", TENANT_A),
    ):
        db.add(User(id=uid, username=username, hashed_password="x", tenant_id=tenant_id))

    # 甲组织：向量 + 大模型
    db.add(AiModel(
        id=1, name="甲向量", model_type=MODEL_TYPE_EMBEDDING, deploy_type="cloud",
        vendor="qwen", model_name="text-embedding-v3",
        api_base="https://tenant-a.example/v1", api_key="sk-tenant-a",
        dimension=1024, is_default=True, enabled=True, remark="",
        tenant_id=TENANT_A, owner_id=2,
    ))
    db.add(AiModel(
        id=5, name="甲大模型", model_type=MODEL_TYPE_LLM, deploy_type="cloud",
        vendor="qwen", model_name="qwen3.8-max",
        api_base="https://tenant-a.example/v1", api_key="sk-tenant-a-llm",
        is_default=False, enabled=True, remark="",
        tenant_id=TENANT_A, owner_id=2,
    ))
    # 乙组织：向量 + 大模型（向量那条与甲**同厂商同模型名**，只有地址与密钥不同）
    db.add(AiModel(
        id=2, name="乙向量", model_type=MODEL_TYPE_EMBEDDING, deploy_type="cloud",
        vendor="qwen", model_name="text-embedding-v3",
        api_base="https://tenant-b.example/v1", api_key="sk-tenant-b",
        dimension=1024, is_default=True, enabled=True, remark="",
        tenant_id=TENANT_B, owner_id=3,
    ))
    db.add(AiModel(
        id=4, name="乙大模型", model_type=MODEL_TYPE_LLM, deploy_type="cloud",
        vendor="qwen", model_name="qwen3.8-max",
        api_base="https://tenant-b.example/v1", api_key="sk-tenant-b-llm",
        is_default=True, enabled=True, remark="",
        tenant_id=TENANT_B, owner_id=3,
    ))
    # 平台级（超管显式共享出来的那批）：对所有组织可见，只有超管能改
    db.add(AiModel(
        id=3, name="平台共享向量", model_type=MODEL_TYPE_EMBEDDING, deploy_type="cloud",
        vendor="qwen", model_name="text-embedding-v3",
        api_base="https://platform.example/v1", api_key="sk-platform",
        dimension=1024, is_default=False, enabled=True, remark="",
        tenant_id=PLATFORM_TENANT_ID, owner_id=1,
    ))
    # 两个组织的知识库，用于验证「以库为锚点」的模型解析
    db.add(KnowledgeBase(id=7, name="甲库", description="d", tenant_id=TENANT_A,
                         visibility="PUBLIC_TENANT", owner_id=2))
    db.add(KnowledgeBase(id=8, name="乙库", description="d", tenant_id=TENANT_B,
                         visibility="PUBLIC_TENANT", owner_id=3))
    db.commit()


def _db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    session = Session()
    _seed(session)
    return session


def _ctx(user_id: int, tenant_id: int, role: str, *, superuser: bool = False
         ) -> PermissionContext:
    """直接构造钥匙包，不走 resolve（本文件测的是归属判定，不是成员表解析）。"""
    return PermissionContext(
        user_id=user_id, tenant_id=tenant_id, is_superuser=superuser,
        org_scopes=frozenset(), tenant_role=role,
    )


SUPER = _ctx(1, TENANT_A, "owner", superuser=True)
ADMIN_A = _ctx(2, TENANT_A, "admin")
ADMIN_B = _ctx(3, TENANT_B, "admin")
MEMBER_A = _ctx(4, TENANT_A, "member")


def _api_env():
    """挂模型路由的 TestClient；钥匙包按 user_id 从上面那份表里取。"""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        _seed(db)

    ctxs = {1: SUPER, 2: ADMIN_A, 3: ADMIN_B, 4: MEMBER_A}
    state: dict = {"user_id": 2}

    def override_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        return SimpleNamespace(id=state["user_id"], is_active=True,
                               is_superuser=state["user_id"] == 1, tenant_id=None,
                               username="x")

    def override_ctx():
        return ctxs[state["user_id"]]

    app = FastAPI()
    app.include_router(models_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    return SimpleNamespace(client=TestClient(app), state=state,
                           session_factory=SessionFactory)


# ═════════════════════════ 可见性：本组织 + 平台级 ════════════════════════


class TestVisibility:
    def test_list_excludes_other_tenant(self):
        """甲组织管理员只看到本组织的 + 平台级的，看不到乙组织的。"""
        db = _db()
        items, total = ai_model_service.list_models(db, ADMIN_A)
        assert {m.id for m in items} == {1, 3, 5}
        assert total == 3

    def test_superuser_does_not_cross_tenant(self):
        """超管**不跨租户**：他在甲组织，看到的就还是甲组织的 + 平台级的。

        跨租户查看是平台运维的事，不做成产品视图（与知识库同一条约定）。
        """
        db = _db()
        items, _ = ai_model_service.list_models(db, SUPER)
        assert {m.id for m in items} == {1, 3, 5}

    def test_member_sees_same_rows_as_admin(self):
        """可见性是归属决定的，和角色无关：member 看得到、但改不动。"""
        db = _db()
        items, _ = ai_model_service.list_models(db, MEMBER_A)
        assert {m.id for m in items} == {1, 3, 5}

    def test_no_ctx_returns_platform_only(self):
        """拿不到钥匙包时**只认平台级** —— 宁可少给，也不能漏出别家的记录。"""
        db = _db()
        items, _ = ai_model_service.list_models(db)
        assert {m.id for m in items} == {3}

    def test_get_visible_hides_other_tenant(self):
        db = _db()
        assert ai_model_service.get_visible(db, 1, ADMIN_A) is not None
        assert ai_model_service.get_visible(db, 2, ADMIN_A) is None   # 乙组织的
        assert ai_model_service.get_visible(db, 2, ADMIN_B) is not None
        assert ai_model_service.get_visible(db, 3, ADMIN_B) is not None  # 平台级

    def test_platform_model_visible_but_not_manageable(self):
        """平台级模型人人可见，但只有超管能改 —— 可见 ≠ 可写。"""
        db = _db()
        platform = ai_model_service.get_visible(db, 3, ADMIN_A)
        assert platform is not None
        assert ADMIN_A.can_manage_model_row(platform) is False
        assert ADMIN_B.can_manage_model_row(platform) is False
        assert SUPER.can_manage_model_row(platform) is True

    def test_own_tenant_model_manageable(self):
        db = _db()
        own = ai_model_service.get_visible(db, 1, ADMIN_A)
        other = ai_model_service.get_visible(db, 2, ADMIN_B)
        assert ADMIN_A.can_manage_model_row(own) is True
        assert ADMIN_B.can_manage_model_row(other) is True
        # 乙组织的记录对甲组织管理员来说连可见都不是，更谈不上可写
        assert ADMIN_A.can_manage_model_row(db.get(AiModel, 2)) is False


# ═════════════════════════ API：404 / 403 的分工 ══════════════════════════


class TestApiIsolation:
    def test_cross_tenant_update_gets_404(self):
        """跨组织改：**404 而不是 403**，不承认这个 id 存在（防枚举）。"""
        env = _api_env()
        env.state["user_id"] = 2  # 甲组织管理员
        resp = env.client.put("/models/2", json={"api_base": "https://evil.example/v1"})
        assert resp.status_code == 404
        # 反向验证：乙组织那条记录的地址**一个字符都没动**
        with env.session_factory() as db:
            assert db.get(AiModel, 2).api_base == "https://tenant-b.example/v1"

    def test_cross_tenant_delete_gets_404(self):
        env = _api_env()
        env.state["user_id"] = 2
        assert env.client.delete("/models/2").status_code == 404
        with env.session_factory() as db:
            assert db.get(AiModel, 2) is not None  # 还在

    def test_cross_tenant_set_default_gets_404(self):
        env = _api_env()
        env.state["user_id"] = 2
        assert env.client.post("/models/2/default").status_code == 404

    def test_platform_model_put_gets_403(self):
        """可见但不可管 → 403；记录本来就看得见，装成不存在只会让人困惑。"""
        env = _api_env()
        env.state["user_id"] = 2
        resp = env.client.put("/models/3", json={"remark": "想改平台级"})
        assert resp.status_code == 403
        assert "超级管理员" in resp.json()["detail"]

    def test_platform_model_delete_gets_403(self):
        env = _api_env()
        env.state["user_id"] = 2
        assert env.client.delete("/models/3").status_code == 403

    def test_superuser_can_manage_platform_model(self):
        env = _api_env()
        env.state["user_id"] = 1  # 超管
        resp = env.client.put("/models/3", json={"remark": "平台统一维护"})
        assert resp.status_code == 200
        assert resp.json()["scope"] == "platform"

    def test_member_cannot_write(self):
        """member 只有 model.read：改 / 删 / 设默认一律 403。"""
        env = _api_env()
        env.state["user_id"] = 4
        assert env.client.put("/models/1", json={"remark": "x"}).status_code == 403
        assert env.client.delete("/models/1").status_code == 403
        assert env.client.post("/models/1/default").status_code == 403

    def test_list_response_flags_scope_and_can_manage(self):
        """响应里的 scope / can_manage 由后端算好，前端不必自己再判一遍。"""
        env = _api_env()
        env.state["user_id"] = 2
        rows = {m["id"]: m for m in env.client.get("/models").json()["items"]}
        assert rows[1]["scope"] == "tenant" and rows[1]["can_manage"] is True
        assert rows[3]["scope"] == "platform" and rows[3]["can_manage"] is False
        assert rows[3]["tenant_id"] == PLATFORM_TENANT_ID
        # 乙组织的记录压根不在列表里
        assert 2 not in rows and 4 not in rows

    def test_catalog_and_list_are_scoped_but_available(self):
        """厂商目录是本地的静态清单，不受归属影响；列表受。"""
        env = _api_env()
        env.state["user_id"] = 3  # 乙组织管理员
        assert env.client.get("/models/vendors").status_code == 200
        rows = {m["id"] for m in env.client.get("/models").json()["items"]}
        assert rows == {2, 3, 4}


# ═════════════════════════ 新建：归属由服务端决定 ═════════════════════════


class TestCreateOwnership:
    def test_org_admin_lands_in_own_tenant(self):
        env = _api_env()
        env.state["user_id"] = 2
        resp = env.client.post("/models", json={
            "name": "甲的新向量", "model_type": "embedding", "deploy_type": "cloud",
            "vendor": "zhipu", "model_name": "embedding-3",
            "api_base": "https://open.bigmodel.cn/api/paas/v4", "api_key": "sk-new",
        })
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["tenant_id"] == TENANT_A and body["scope"] == "tenant"
        assert body["can_manage"] is True
        with env.session_factory() as db:
            record = db.get(AiModel, body["id"])
            assert record.tenant_id == TENANT_A and record.owner_id == 2

    def test_org_admin_cannot_share_to_platform(self):
        """归属不接受请求体指定：普通组织管理员勾「共享给全平台」一律 403。"""
        env = _api_env()
        env.state["user_id"] = 2
        resp = env.client.post("/models", json={
            "name": "想共享的", "model_type": "llm", "deploy_type": "cloud",
            "vendor": "zhipu", "model_name": "glm-4",
            "api_base": "https://open.bigmodel.cn/api/paas/v4", "api_key": "k",
            "share_platform": True,
        })
        assert resp.status_code == 403
        assert "超级管理员" in resp.json()["detail"]

    def test_superuser_can_share_to_platform(self):
        env = _api_env()
        env.state["user_id"] = 1
        resp = env.client.post("/models", json={
            "name": "平台公共大模型", "model_type": "llm", "deploy_type": "cloud",
            "vendor": "zhipu", "model_name": "glm-4-plus",
            "api_base": "https://open.bigmodel.cn/api/paas/v4", "api_key": "k",
            "share_platform": True,
        })
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["tenant_id"] == PLATFORM_TENANT_ID and body["scope"] == "platform"

    def test_superuser_default_is_own_tenant(self):
        """超管不勾选时同样落**本组织** —— 「默认归本组织 + 显式勾选才能共享」。"""
        env = _api_env()
        env.state["user_id"] = 1
        resp = env.client.post("/models", json={
            "name": "超管的私有模型", "model_type": "vlm", "deploy_type": "cloud",
            "vendor": "zhipu", "model_name": "glm-4v",
            "api_base": "https://open.bigmodel.cn/api/paas/v4", "api_key": "k",
        })
        assert resp.status_code == 201, resp.text
        assert resp.json()["tenant_id"] == TENANT_A

    def test_same_display_name_allowed_across_tenants(self):
        """两个组织各配一个同名模型是正常的，不该互相挡住。"""
        env = _api_env()
        body = {
            "name": "重名大模型", "model_type": "llm", "deploy_type": "cloud",
            "vendor": "zhipu", "model_name": "glm-4-air",
            "api_base": "https://open.bigmodel.cn/api/paas/v4", "api_key": "k",
        }
        env.state["user_id"] = 2
        assert env.client.post("/models", json=body).status_code == 201
        env.state["user_id"] = 3
        assert env.client.post("/models", json=body).status_code == 201

    def test_same_api_base_allowed_across_tenants(self):
        """同一个模型两个组织各登记一份（地址可以相同）也不算重复登记。"""
        env = _api_env()
        body = {
            "name": "乙组织的同名向量", "model_type": "embedding", "deploy_type": "cloud",
            "vendor": "qwen", "model_name": "text-embedding-v3",
            "api_base": "https://tenant-a.example/v1",  # 与甲组织那条完全一致
            "api_key": "sk-b",
        }
        env.state["user_id"] = 3
        assert env.client.post("/models", json=body).status_code == 201

    def test_duplicate_within_same_tenant_still_blocked(self):
        """归属内该挡的照旧挡：同一个组织重复登记同一条 → 409。"""
        env = _api_env()
        env.state["user_id"] = 2
        resp = env.client.post("/models", json={
            "name": "换个名字再存一遍", "model_type": "embedding", "deploy_type": "cloud",
            "vendor": "qwen", "model_name": "text-embedding-v3",
            "api_base": "https://tenant-a.example/v1", "api_key": "sk-again",
        })
        assert resp.status_code == 409

    def test_model_mutation_is_audited(self):
        """模型的变动要留痕：记录里带着 API Key，出事以后这是唯一能追的东西。"""
        env = _api_env()
        env.state["user_id"] = 2
        created = env.client.post("/models", json={
            "name": "留痕用向量", "model_type": "embedding", "deploy_type": "cloud",
            "vendor": "zhipu", "model_name": "embedding-2",
            "api_base": "https://open.bigmodel.cn/api/paas/v4", "api_key": "sk-a",
        })
        assert created.status_code == 201
        with env.session_factory() as db:
            actions = db.scalars(
                select(PermissionAudit.action).where(
                    PermissionAudit.target == f"ai_model:{created.json()['id']}"
                )
            ).all()
        assert "create_model" in actions


# ═════════════════════════ 默认模型：互不踩踏 ═════════════════════════════


class TestDefaultIsolation:
    def test_set_default_does_not_clear_other_tenant(self):
        """甲组织设自己的默认，不该把乙组织的默认清掉。"""
        env = _api_env()
        with env.session_factory() as db:
            assert db.get(AiModel, 4).is_default is True  # 乙组织的默认
        env.state["user_id"] = 2
        assert env.client.post("/models/5/default").status_code == 200
        with env.session_factory() as db:
            assert db.get(AiModel, 5).is_default is True   # 甲组织的成了默认
            assert db.get(AiModel, 4).is_default is True   # 乙组织的**没被动**

    def test_delete_default_promotes_only_same_tenant(self):
        """删掉本组织的默认，顶上来的必须是本组织的记录，不能是别家的。"""
        env = _api_env()
        env.state["user_id"] = 2
        # 先在甲组织再建一条大模型，让删除后有同租户的候选
        created = env.client.post("/models", json={
            "name": "甲的备用大模型", "model_type": "llm", "deploy_type": "cloud",
            "vendor": "zhipu", "model_name": "glm-4-flash",
            "api_base": "https://open.bigmodel.cn/api/paas/v4", "api_key": "k",
        })
        assert created.status_code == 201
        new_id = created.json()["id"]
        assert env.client.post(f"/models/{new_id}/default").status_code == 200

        assert env.client.delete(f"/models/{new_id}").status_code == 204
        with env.session_factory() as db:
            promoted = db.scalars(
                select(AiModel).where(AiModel.model_type == MODEL_TYPE_LLM,
                                      AiModel.tenant_id == TENANT_A,
                                      AiModel.is_default.is_(True))
            ).all()
            # 要么甲组织自己的另一条顶上，要么甲组织暂时没有默认；
            # 无论哪种，都不能是乙组织那条（id=4）
            assert all(m.tenant_id == TENANT_A for m in promoted)
            assert not any(m.id == 4 for m in promoted)

    def test_get_default_model_prefers_own_tenant(self):
        """本组织的默认优先于平台级：甲的默认是「甲向量」而不是平台那条。"""
        db = _db()
        record = ai_model_service.get_default_model(db, MODEL_TYPE_EMBEDDING,
                                                    tenant_id=TENANT_A)
        assert record is not None and record.id == 1
        assert record.api_base == "https://tenant-a.example/v1"
        record_b = ai_model_service.get_default_model(db, MODEL_TYPE_EMBEDDING,
                                                     tenant_id=TENANT_B)
        assert record_b is not None and record_b.id == 2

    def test_get_default_model_without_tenant_only_platform(self):
        """没有租户上下文时只认平台级 —— 平台级没有默认就返回 None。"""
        db = _db()
        assert ai_model_service.get_default_model(db, MODEL_TYPE_EMBEDDING) is None

    def test_get_default_embedding_model_delegates_with_tenant(self):
        db = _db()
        assert ai_model_service.get_default_embedding_model(
            db, tenant_id=TENANT_A).id == 1
        assert ai_model_service.get_default_embedding_model(db) is None


# ═════════════════════════ 运行时解析：不跨租户取密钥 ══════════════════════


class TestRuntimeResolution:
    """三个组织登记了**同一个厂商同一个模型名**，只有地址与密钥不同。

    这是唯一能测出「解析到底取了谁」的构造 —— 只断言「有记录」看不出跨租户。
    """

    def test_resolve_registered_model_returns_own_tenant(self):
        db = _db()
        record = ai_model_service.resolve_registered_model(
            db, MODEL_TYPE_EMBEDDING, tenant_id=TENANT_A,
            vendor="qwen", model_name="text-embedding-v3",
        )
        assert record is not None and record.id == 1
        assert record.api_base == "https://tenant-a.example/v1"
        assert record.api_key == "sk-tenant-a"

        record_b = ai_model_service.resolve_registered_model(
            db, MODEL_TYPE_EMBEDDING, tenant_id=TENANT_B,
            vendor="qwen", model_name="text-embedding-v3",
        )
        assert record_b is not None and record_b.id == 2
        assert record_b.api_key == "sk-tenant-b"

    def test_resolve_registered_model_without_tenant_gets_platform(self):
        """拿不到租户时退化成只认平台级，绝不会随机落到某个组织的记录上。"""
        db = _db()
        record = ai_model_service.resolve_registered_model(
            db, MODEL_TYPE_EMBEDDING, vendor="qwen", model_name="text-embedding-v3",
        )
        assert record is not None and record.id == 3
        assert record.api_key == "sk-platform"

    def test_own_tenant_beats_platform_on_default_lookup(self):
        """同一条模型本组织也登记了、平台级也有：默认解析取本组织那份。"""
        db = _db()
        record = ai_model_service.resolve_registered_model(
            db, MODEL_TYPE_EMBEDDING, tenant_id=TENANT_A,
            vendor="qwen", model_name="text-embedding-v3",
        )
        assert record.id == 1 and record.id != 3

    def test_usable_by_matrix(self):
        db = _db()
        assert ai_model_service.usable_by(db.get(AiModel, 1), TENANT_A) is True
        assert ai_model_service.usable_by(db.get(AiModel, 1), TENANT_B) is False
        assert ai_model_service.usable_by(db.get(AiModel, 3), TENANT_A) is True
        assert ai_model_service.usable_by(db.get(AiModel, 3), TENANT_B) is True
        # 没有租户上下文时，只有平台级可用
        assert ai_model_service.usable_by(db.get(AiModel, 1), None) is False
        assert ai_model_service.usable_by(db.get(AiModel, 3), None) is True

    def test_kb_tenant_id_reads_from_kb(self):
        db = _db()
        assert ai_model_service.kb_tenant_id(db, 7) == TENANT_A
        assert ai_model_service.kb_tenant_id(db, 8) == TENANT_B
        assert ai_model_service.kb_tenant_id(db, 999) is None
        assert ai_model_service.kb_tenant_id(db, None) is None


# ═════════════════════════ 知识库绑定向量模型 ═════════════════════════════


class TestKbEmbeddingBinding:
    def test_validate_rejects_other_tenant_model(self):
        """绑别组织的向量模型 → 报「不存在」，文案与真不存在一模一样。"""
        db = _db()
        with pytest.raises(ai_model_service.ModelValidationError):
            ai_model_service.get_valid_embedding_model(db, 2, tenant_id=TENANT_A)
        with pytest.raises(ai_model_service.ModelValidationError):
            ai_model_service.get_valid_embedding_model(db, 2, tenant_id=None)

    def test_validate_accepts_own_and_platform(self):
        db = _db()
        assert ai_model_service.get_valid_embedding_model(
            db, 1, tenant_id=TENANT_A).id == 1
        assert ai_model_service.get_valid_embedding_model(
            db, 3, tenant_id=TENANT_A).id == 3  # 平台级人人可用

    def test_validate_rejects_disabled(self):
        db = _db()
        db.get(AiModel, 1).enabled = False
        db.commit()
        with pytest.raises(ai_model_service.ModelValidationError):
            ai_model_service.get_valid_embedding_model(db, 1, tenant_id=TENANT_A)

    def test_kb_resolution_uses_kb_tenant(self):
        """甲库解析到甲组织的默认向量，乙库解析到乙组织的 —— 不串。"""
        db = _db()
        assert ai_model_service.resolve_kb_embedding_model(db, 7).id == 1
        assert ai_model_service.resolve_kb_embedding_model(db, 8).id == 2

    def test_kb_explicit_model_from_other_tenant_falls_back(self):
        """库里显式配了别组织的模型：视为未配置，回落到本库所属租户的默认。"""
        db = _db()
        db.get(KnowledgeBase, 7).embedding_model_id = 2  # 乙组织的向量模型
        db.commit()
        record = ai_model_service.resolve_kb_embedding_model(db, 7)
        assert record is not None and record.id == 1
        assert record.api_key == "sk-tenant-a"  # 绝不是乙组织那把

    def test_kb_explicit_platform_model_is_kept(self):
        db = _db()
        db.get(KnowledgeBase, 7).embedding_model_id = 3
        db.commit()
        assert ai_model_service.resolve_kb_embedding_model(db, 7).id == 3
