"""工作流「知识库检索」节点必须按**调用方**的可见范围过滤。

修复前的两个洞（只读审计发现，均已实测复现）：

1. `_kb_tenant_filter` 只拼 `tenant_id == 调用方租户`。主 RAG 路径的
   `permission_service.milvus_prefilter()` 还有后半截
   `AND (visibility == 公开 OR scope_id IN 组织钥匙 OR owner_id == 本人)`，
   这条路径上整个缺失 —— 于是**同租户任何人**在工作流里填一个库 id，就能把
   该库里标着 PRIVATE / 别人组织 SCOPE 的文档全文检索出来，送进 LLM 上下文。
2. `_check_kb` 只校验「存在 + 未删除 + 同租户」，**不校验可见性** ——
   kb_id 是自增整数、可直接枚举，连"这个库我看不到"都不影响。
   跨租户那条（安全审计 F-005）当时已经修了，同租户这条漏了。

本文件把两件事钉住：
- 检索用的过滤表达式 = 调用方钥匙包拼出来的那条（含可见性三档）；
- 库不可见（或拿不到调用方身份）时**直接拒绝**，不放行。
"""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.workflow_engine.executors import knowledge as knowledge_mod
from app.db.base_class import Base
from app.models.knowledge import KnowledgeBase
from app.models.tenant import OrgUnit, UserOrgUnit
from app.models.user import User

TENANT = 1
OTHER_TENANT = 2
OWNER, COLLEAGUE, STRANGER, ROOT = 11, 12, 13, 19
ORG_CLASS = 5

KB_PUBLIC = 101      # 全校公开
KB_PRIVATE = 102     # 仅自己（owner=OWNER）
KB_SCOPE = 103       # 指定组织（2301 班）
KB_SCOPE_OTHER = 104  # 别的组织可见（另一个班）
KB_OTHER_TENANT = 105


@pytest.fixture()
def db_env(monkeypatch):
    """内存 SQLite + 把它装成 `app.db.session.SessionLocal`。

    执行器内部是 `from app.db.session import SessionLocal`（函数内导入），
    所以替换模块属性即可生效，不必碰真实 MySQL。
    """
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401

    Base.metadata.create_all(bind=engine)

    with SessionFactory() as db:
        for uid in (OWNER, COLLEAGUE, STRANGER, ROOT):
            db.add(User(id=uid, username=f"u{uid}", hashed_password="x",
                        tenant_id=TENANT, is_superuser=uid == ROOT))
        db.add(User(id=90, username="other", hashed_password="x",
                    tenant_id=OTHER_TENANT))
        # 组织：COLLEAGUE 在 2301 班（钥匙 {5}），STRANGER 无组织
        db.add(OrgUnit(id=ORG_CLASS, tenant_id=TENANT, unit_type="class", name="2301班"))
        db.add(OrgUnit(id=ORG_CLASS + 1, tenant_id=TENANT, unit_type="class", name="2302班"))
        db.add(UserOrgUnit(user_id=COLLEAGUE, org_unit_id=ORG_CLASS))

        db.add(KnowledgeBase(id=KB_PUBLIC, name="公开库", description="d",
                             tenant_id=TENANT, visibility="PUBLIC_TENANT",
                             owner_id=OWNER))
        db.add(KnowledgeBase(id=KB_PRIVATE, name="私有库", description="d",
                             tenant_id=TENANT, visibility="PRIVATE", owner_id=OWNER))
        db.add(KnowledgeBase(id=KB_SCOPE, name="班级库", description="d",
                             tenant_id=TENANT, visibility="SCOPE", scope_id=ORG_CLASS,
                             owner_id=OWNER))
        db.add(KnowledgeBase(id=KB_SCOPE_OTHER, name="别班库", description="d",
                             tenant_id=TENANT, visibility="SCOPE",
                             scope_id=ORG_CLASS + 1, owner_id=OWNER))
        db.add(KnowledgeBase(id=KB_OTHER_TENANT, name="别家库", description="d",
                             tenant_id=OTHER_TENANT, visibility="PUBLIC_TENANT",
                             owner_id=90))
        db.commit()

    monkeypatch.setattr("app.db.session.SessionLocal", SessionFactory)
    return SimpleNamespace(session_factory=SessionFactory)


# ── 1. 库不可见就拒绝 ──────────────────────────────────────────────────────

def test_private_kb_not_visible_to_same_tenant_colleague(db_env):
    """同租户、但库是别人的 PRIVATE：拒绝（这是修复前最大的洞）。"""
    with pytest.raises(ValueError):
        knowledge_mod._check_kb(KB_PRIVATE, TENANT, COLLEAGUE)
    # 所有者本人照常可用
    assert knowledge_mod._check_kb(KB_PRIVATE, TENANT, OWNER) is None


def test_scope_kb_requires_org_key(db_env):
    """SCOPE 库：有该组织钥匙才放行，没钥匙拒绝。"""
    assert knowledge_mod._check_kb(KB_SCOPE, TENANT, COLLEAGUE) is None  # 2301 班成员
    with pytest.raises(ValueError):
        knowledge_mod._check_kb(KB_SCOPE, TENANT, STRANGER)  # 无任何组织钥匙
    with pytest.raises(ValueError):
        knowledge_mod._check_kb(KB_SCOPE_OTHER, TENANT, COLLEAGUE)  # 钥匙不匹配


def test_public_kb_ok_and_cross_tenant_still_denied(db_env):
    """公开库同租户都能用；跨租户照旧拒绝。"""
    assert knowledge_mod._check_kb(KB_PUBLIC, TENANT, STRANGER) is None
    with pytest.raises(ValueError):
        knowledge_mod._check_kb(KB_OTHER_TENANT, TENANT, COLLEAGUE)


def test_missing_caller_identity_is_denied(db_env):
    """拿不到调用方身份时**不放行** —— 同租户 ≠ 可读。"""
    with pytest.raises(ValueError):
        knowledge_mod._check_kb(KB_PUBLIC, TENANT, None)


# ── 2. 检索用的过滤表达式 = 调用方钥匙包（含可见性三档） ────────────────────

def _capture_prefilter(db_env, monkeypatch, user_id: int) -> str:
    seen: dict[str, str] = {}

    def fake_search(query, *, top_k=None, kb_id=None, embedding_config=None,
                    permission=None):
        seen["permission"] = permission or ""
        return []

    monkeypatch.setattr("app.haystack.pipelines.search", fake_search)
    monkeypatch.setattr(knowledge_mod, "_resolve_kb_embedding_config", lambda _kb: None)
    knowledge_mod._do_search("随便问一句", KB_PUBLIC, 5, user_id)
    return seen["permission"]


def test_prefilter_contains_visibility_not_just_tenant(db_env, monkeypatch):
    """修复前这里只有 `tenant_id == 1`，可见性整个丢了。"""
    expr = _capture_prefilter(db_env, monkeypatch, COLLEAGUE)
    assert f"tenant_id == {TENANT}" in expr
    assert 'visibility == "PUBLIC_TENANT"' in expr      # 公开的那一档
    assert "owner_id ==" in expr                        # 本人上传的
    assert f"scope_id in [{ORG_CLASS}]" in expr          # 组织钥匙（2301 班）


def test_prefilter_omits_scope_clause_without_org_keys(db_env, monkeypatch):
    """没有组织钥匙的人，表达式里不该出现 scope 分支（也不该拼成空列表）。"""
    expr = _capture_prefilter(db_env, monkeypatch, STRANGER)
    assert "scope_id in" not in expr
    assert f"tenant_id == {TENANT}" in expr


def test_prefilter_superuser_is_tenant_wide(db_env, monkeypatch):
    """超管在本租户内全可见（与 can_read_row 一致）。"""
    expr = _capture_prefilter(db_env, monkeypatch, ROOT)
    assert expr == f"tenant_id == {TENANT}"


def test_do_search_refuses_without_identity(db_env, monkeypatch):
    """拿不到身份就拒绝检索，而不是退回"只过滤租户"。"""
    from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

    monkeypatch.setattr(knowledge_mod, "_resolve_kb_embedding_config", lambda _kb: None)
    with pytest.raises(ClassifiedError) as ei:
        knowledge_mod._do_search("x", KB_PUBLIC, 5, None)
    # 身份缺失有专属错误码，不再混进「知识库不存在」
    assert ei.value.code == ErrorCode.KNOWLEDGE_ACCESS_DENIED
