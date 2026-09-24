"""RAG 向量污染测试（真实 Milvus，Tenant A 写入 / Tenant B 召回的跨租户防线）。

连的是任务给定的真实实例（默认 http://106.75.245.188:19530，可用
TEST_MILVUS_URI 覆盖）。使用独立测试集合，测完即删，不碰业务集合。
服务不可达时整文件 skip（不阻塞离线回归）。

不依赖真实 embedding 服务：写入的向量直接用确定性的伪随机数组构造——
本测试验证的是**过滤表达式的剪枝行为**，不是相似度质量；同源向量互相最近
即可完成「B 租户能否召回 A 租户数据」的判定。
"""
import math
import os

import pytest

pymilvus = pytest.importorskip("pymilvus", reason="未安装 pymilvus")

TEST_URI = os.environ.get("TEST_MILVUS_URI", "http://106.75.245.188:19530")
TEST_COLLECTION = os.environ.get("TEST_MILVUS_COLLECTION", "enjiu_isolation_audit")


def _vec(seed: int, dim: int = 64) -> list[float]:
    """确定性的伪随机向量：同 seed 同向量，不同 seed 相似度低。"""
    return [
        round(math.sin(seed * 0.37 + i * 0.11) * 0.9, 4) for i in range(dim)
    ]


@pytest.fixture(scope="module")
def milvus_env():
    """独立测试集合（新 schema 带权限字段）；连不上则 skip 全文件。"""
    from app.core.config import settings
    from app.services import milvus_client

    try:
        client = pymilvus.MilvusClient(uri=TEST_URI, timeout=8)
        client.list_collections()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"测试 Milvus 不可达（{TEST_URI}）：{exc}")

    saved = (settings.MILVUS_URI, settings.MILVUS_COLLECTION, settings.EMBEDDING_DIM)
    settings.MILVUS_URI = TEST_URI
    settings.MILVUS_COLLECTION = TEST_COLLECTION
    settings.EMBEDDING_DIM = 64
    milvus_client._client = None
    milvus_client._collection_fields_cache.clear()
    try:
        if client.has_collection(TEST_COLLECTION):
            client.drop_collection(TEST_COLLECTION)
        milvus_client.ensure_collection(64)
        yield milvus_client
    finally:
        try:
            if client.has_collection(TEST_COLLECTION):
                client.drop_collection(TEST_COLLECTION)
        finally:
            settings.MILVUS_URI, settings.MILVUS_COLLECTION, settings.EMBEDDING_DIM = saved
            milvus_client._client = None
            milvus_client._collection_fields_cache.clear()
            client.close()


def _flush(milvus_client) -> None:
    """强制落盘：insert 后立即可见（绕开 Milvus 的读一致性延迟）。"""
    milvus_client._get_client().flush(TEST_COLLECTION)


def _search_until_hit(milvus_client, vector, permission, task_id, timeout=8.0):
    """正向断言的轮询重试：一致性窗口内偶尔需要几百毫秒数据才可见。"""
    import time as _time

    deadline = _time.monotonic() + timeout
    while True:
        hits = milvus_client.search(vector, top_k=5, permission=permission)
        if any(h.get("task_id") == task_id for h in hits):
            return hits
        if _time.monotonic() >= deadline:
            return hits


def _row(task_id: str, tenant: int, text: str, seed: int, **perm) -> dict:
    from app.services import milvus_client

    return {
        **milvus_client.build_row(
            kb_id=1, task_id=task_id, filename=f"{task_id}.pdf",
            media_type="document", content_kind="text", chunk_index=0,
            start_ms=0, end_ms=0, text=text, **perm,
        ),
        "vector": _vec(seed),
    }


def test_rag_cross_tenant_pollution_blocked(milvus_env):
    """向量污染测试：A 租户写入敏感文本，B 租户用同一向量发起检索，
    即使相似度最高也必须被前置过滤剪掉；A 租户自己可召回。"""
    from app.services.permission_service import PermissionContext

    milvus_env.insert_rows([
        _row("t-tenantA", 1, "TenantA-敏感内部资料：校企合作分成比例 37%",
             seed=101, tenant_id=1, owner_id=11, visibility="PUBLIC_TENANT"),
        _row("t-tenantB", 2, "TenantB-公开课表", seed=202,
             tenant_id=2, owner_id=22, visibility="PUBLIC_TENANT"),
    ])
    _flush(milvus_env)

    tenant_b = PermissionContext(user_id=22, tenant_id=2, org_scopes=frozenset())
    tenant_a = PermissionContext(user_id=11, tenant_id=1, org_scopes=frozenset())

    # B 用「A 的原始向量」检索（物理上最相似的查询）：A 的内容必须不被召回
    hits_b = milvus_env.search(_vec(101), top_k=5, permission=tenant_b.milvus_prefilter())
    assert all(h["task_id"] != "t-tenantA" for h in hits_b), (
        f"跨租户召回泄露：{[h['task_id'] for h in hits_b]}"
    )
    # B 只能召回自己的内容
    assert [h["task_id"] for h in hits_b] == ["t-tenantB"]

    # A 自己检索同一向量：正常召回自己的敏感内容（一致性窗口内重试）
    hits_a = _search_until_hit(
        milvus_env, _vec(101), tenant_a.milvus_prefilter(), "t-tenantA")
    assert any(h["task_id"] == "t-tenantA" for h in hits_a)


def test_rag_visibility_private_blocks_outsider(milvus_env):
    """同租户内 PRIVATE 内容：非所有者即便相似度拉满也不召回。"""
    from app.services.permission_service import PermissionContext

    milvus_env.insert_rows([
        _row("t-priv", 1, "私人笔记：绩效自评草稿", seed=303,
             tenant_id=1, owner_id=11, visibility="PRIVATE"),
    ])
    _flush(milvus_env)
    owner = PermissionContext(user_id=11, tenant_id=1)
    colleague = PermissionContext(user_id=99, tenant_id=1)

    hits_colleague = milvus_env.search(
        _vec(303), top_k=5, permission=colleague.milvus_prefilter())
    # 同租户的公开数据允许出现（合法）；PRIVATE 条目必须被剪掉
    assert all(
        h["task_id"] != "t-priv" and h.get("visibility") != "PRIVATE"
        for h in hits_colleague
    ), f"PRIVATE 内容被非所有者召回：{hits_colleague}"

    hits_owner = _search_until_hit(
        milvus_env, _vec(303), owner.milvus_prefilter(), "t-priv")
    assert any(h["task_id"] == "t-priv" for h in hits_owner)


def test_rag_scope_visibility_respects_keys(milvus_env):
    """SCOPE 内容：持有组织钥匙召回，无钥匙剪掉。"""
    from app.services.permission_service import PermissionContext

    milvus_env.insert_rows([
        _row("t-scope", 1, "2301班内部讲义", seed=404,
             tenant_id=1, owner_id=11, scope_id=5, visibility="SCOPE"),
    ])
    _flush(milvus_env)
    holder = PermissionContext(user_id=77, tenant_id=1, org_scopes=frozenset({5}))
    outsider = PermissionContext(user_id=88, tenant_id=1, org_scopes=frozenset({9}))

    assert any(h["task_id"] == "t-scope" for h in _search_until_hit(
        milvus_env, _vec(404), holder.milvus_prefilter(), "t-scope"))
    assert all(h["task_id"] != "t-scope" for h in milvus_env.search(
        _vec(404), top_k=5, permission=outsider.milvus_prefilter()))


def test_no_permission_filter_keeps_legacy_behaviour(milvus_env):
    """不传 permission（内部维护场景）不过滤：向后兼容口径不受影响。"""
    hits = milvus_env.search(_vec(101), top_k=10)
    assert len(hits) >= 2  # 两个租户的内容都在（维护视角）
