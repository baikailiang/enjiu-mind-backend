"""混合检索（BM25 + 向量）与可选重排的测试。

单元测试不依赖 Milvus / 网络；集成测试连真实 Milvus（`TEST_MILVUS_URI`，
默认用 settings 里的 MILVUS_URI），使用独立测试集合，测完即删。
"""
import os
import time

import pytest

from app.core.config import settings
from app.services import milvus_client, rerank_client


class _FakeSearchClient:
    """按 anns_field 返回预置命中的假客户端，记录每次调用参数。"""

    def __init__(self, results=None, fail_fields=()):
        self.results = results or {}
        self.fail_fields = set(fail_fields)
        self.calls = []

    def search(self, **kwargs):
        self.calls.append(kwargs)
        field = kwargs.get("anns_field")
        if field in self.fail_fields:
            raise RuntimeError(f"{field} 检索失败")
        return [self.results.get(field, [])]


def _hit(row_id, score, text, vector=None, **extra):
    hit = {"id": row_id, "distance": score, "text": text, **extra}
    if vector is not None:
        hit["vector"] = vector
    return hit


def _patch_schema(monkeypatch, *, hybrid=True, permission_fields=True):
    monkeypatch.setattr(milvus_client, "_supports_hybrid", lambda name: hybrid)
    monkeypatch.setattr(
        milvus_client,
        "_collection_has_permission_fields",
        lambda name: permission_fields,
    )
    monkeypatch.setattr(milvus_client, "_resolve_rerank_config", lambda kb_id: None)


def test_hybrid_search_applies_same_filter_to_both_channels(monkeypatch):
    client = _FakeSearchClient(
        {
            "vector": [_hit(1, 0.7, "向量命中")],
            "sparse": [_hit(2, 3.5, "稀疏命中", [0.0, 1.0])],
        }
    )
    monkeypatch.setattr(milvus_client, "_get_client", lambda: client)
    _patch_schema(monkeypatch)
    monkeypatch.setattr(settings, "RAG_HYBRID_ENABLED", True)
    monkeypatch.setattr(settings, "RAG_HYBRID_CANDIDATE_K", 2)

    results = milvus_client.search(
        [1.0, 0.0],
        top_k=2,
        kb_id=7,
        permission="tenant_id == 1",
        query_text="稀疏",
    )

    assert len(client.calls) == 2
    dense_call, sparse_call = client.calls
    assert dense_call["anns_field"] == "vector"
    assert sparse_call["anns_field"] == "sparse"
    # 权限过滤对两路必须完全一致，否则稀疏通道会成为越权入口
    assert dense_call["filter"] == sparse_call["filter"] == (
        "kb_id == 7 and tenant_id == 1"
    )
    assert sparse_call["data"] == ["稀疏"]
    assert sparse_call["search_params"] == {"metric_type": "BM25"}
    assert {record["id"] for record in results} == {1, 2}


def test_sparse_failure_falls_back_to_dense(monkeypatch):
    client = _FakeSearchClient(
        {"vector": [_hit(1, 0.8, "向量命中")]}, fail_fields={"sparse"}
    )
    monkeypatch.setattr(milvus_client, "_get_client", lambda: client)
    _patch_schema(monkeypatch)
    monkeypatch.setattr(settings, "RAG_HYBRID_ENABLED", True)

    results = milvus_client.search(
        [1.0, 0.0], top_k=1, query_text="任意查询"
    )

    assert [record["id"] for record in results] == [1]


def test_old_schema_uses_dense_only(monkeypatch):
    client = _FakeSearchClient({"vector": [_hit(1, 0.8, "向量命中")]})
    monkeypatch.setattr(milvus_client, "_get_client", lambda: client)
    _patch_schema(monkeypatch, hybrid=False)

    results = milvus_client.search([1.0, 0.0], top_k=1, query_text="任意查询")

    assert [call["anns_field"] for call in client.calls] == ["vector"]
    assert [record["id"] for record in results] == [1]


def test_rrf_fusion_ranks_shared_hit_first_and_fills_cosine():
    dense = [
        _hit(1, 0.7, "只在向量通道"),
        _hit(2, 0.6, "两路都命中"),
    ]
    sparse = [
        _hit(2, 4.0, "两路都命中"),
        _hit(3, 3.0, "只在稀疏通道", [1.0, 0.0]),
    ]

    records = milvus_client._fuse_records(
        dense, sparse, [1.0, 0.0], list(milvus_client.SEARCH_OUTPUT_FIELDS)
    )

    assert [record["id"] for record in records] == [2, 1, 3]
    # 只在稀疏通道命中的记录用库里的向量现算余弦，保持 score 的旧语义
    assert records[-1]["score"] == pytest.approx(1.0)


def _rerank_config() -> rerank_client.RerankConfig:
    return rerank_client.RerankConfig(
        api_url="http://rerank.invalid",
        api_key="",
        model="rerank-test",
        timeout=8.0,
        protocol="generic",
        source="test",
    )


def test_rerank_failure_keeps_fused_order(monkeypatch):
    monkeypatch.setattr(
        rerank_client,
        "ranking",
        lambda query, documents, **kwargs: (_ for _ in ()).throw(
            RuntimeError("boom")
        ),
    )
    records = [{"id": 1}, {"id": 2}, {"id": 3}]

    assert (
        milvus_client._rerank_records("查询", records, 2, _rerank_config())
        == records
    )


def test_rerank_reorders_candidates_and_keeps_tail(monkeypatch):
    monkeypatch.setattr(settings, "RAG_RERANK_TOP_N", 3)
    monkeypatch.setattr(
        rerank_client, "ranking", lambda query, documents, **kwargs: [2, 0, 1]
    )
    records = [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}]

    ordered = milvus_client._rerank_records(
        "查询", records, 2, _rerank_config()
    )

    assert [record["id"] for record in ordered] == [3, 1, 2, 4]


def test_rerank_bad_indexes_do_not_break_search(monkeypatch):
    monkeypatch.setattr(
        rerank_client,
        "ranking",
        lambda query, documents, **kwargs: ["bad", 99, -1],
    )
    records = [{"id": 1}, {"id": 2}]

    assert (
        milvus_client._rerank_records("查询", records, 1, _rerank_config())
        == records
    )


def test_pipeline_search_forwards_query_to_hybrid(monkeypatch):
    from app.haystack import components, pipelines

    captured = {}
    monkeypatch.setattr(
        components.embedding_router,
        "embed_texts",
        lambda texts, config=None: [[0.1, 0.2]],
    )

    def fake_search(vector, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(milvus_client, "search", fake_search)

    assert pipelines.search(
        "混合检索问题", top_k=2, kb_id=3, permission="tenant_id == 1"
    ) == []
    assert captured["query_text"] == "混合检索问题"
    assert captured["top_k"] == 2
    assert captured["kb_id"] == 3
    assert captured["permission"] == "tenant_id == 1"


def test_haystack_retriever_forwards_query_text(monkeypatch):
    from app.haystack.components import MilvusMediaRetriever

    captured = {}
    monkeypatch.setattr(
        milvus_client,
        "search",
        lambda vector, **kwargs: captured.update(kwargs) or [],
    )

    MilvusMediaRetriever(top_k=3).run(
        [0.1, 0.2], query="原始问题", permission="tenant_id == 1"
    )

    assert captured["query_text"] == "原始问题"
    assert captured["top_k"] == 3


def _generic_rerank_config() -> rerank_client.RerankConfig:
    return rerank_client.RerankConfig(
        api_url="http://rerank.invalid",
        api_key="",
        model="rerank-test",
        timeout=8.0,
        protocol="generic",
        source="env",
    )


def test_rerank_client_returns_none_on_network_error(monkeypatch):
    class _BoomClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            raise RuntimeError("网络不可达")

    monkeypatch.setattr(rerank_client.httpx, "Client", _BoomClient)

    assert (
        rerank_client.ranking(
            "查询", ["文档一", "文档二"], config=_generic_rerank_config()
        )
        is None
    )


def test_rerank_client_parses_and_sorts_results(monkeypatch):
    captured = {}

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url=None, headers=None, json=None):
            captured.update({"url": url, "headers": headers, "json": json})
            return _Response()

    monkeypatch.setattr(rerank_client.httpx, "Client", _Client)

    assert (
        rerank_client.ranking(
            "查询", ["文档一", "文档二"], config=_generic_rerank_config()
        )
        == [1, 0]
    )
    assert captured["json"]["query"] == "查询"
    assert captured["json"]["documents"] == ["文档一", "文档二"]


def test_rerank_client_uses_dashscope_native_protocol(monkeypatch):
    captured = {}

    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "output": {
                    "results": [
                        {"index": 1, "relevance_score": 0.91},
                        {"index": 0, "relevance_score": 0.12},
                    ]
                }
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url=None, headers=None, json=None):
            captured.update({"url": url, "headers": headers, "json": json})
            return _Response()

    monkeypatch.setattr(rerank_client.httpx, "Client", _Client)
    config = rerank_client.RerankConfig(
        api_url=(
            "https://ws.cn-beijing.maas.aliyuncs.com/api/v1"
            "/services/rerank/text-rerank/text-rerank"
        ),
        api_key="secret",
        model="qwen3.7-text-rerank",
        timeout=8.0,
        protocol="dashscope",
        source="model_center",
    )

    assert (
        rerank_client.ranking("查询", ["文档一", "文档二"], config=config)
        == [1, 0]
    )
    assert captured["json"] == {
        "model": "qwen3.7-text-rerank",
        "input": {"query": "查询", "documents": ["文档一", "文档二"]},
        "parameters": {"top_n": 2},
    }
    assert captured["headers"]["Authorization"] == "Bearer secret"


def test_rerank_client_invalid_response_returns_none(monkeypatch):
    class _Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"index": "x", "relevance_score": "bad"}]}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            return _Response()

    monkeypatch.setattr(rerank_client.httpx, "Client", _Client)

    assert (
        rerank_client.ranking(
            "查询", ["文档一"], config=_generic_rerank_config()
        )
        is None
    )


def test_rerank_config_prefers_model_center_and_honors_switch(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(settings, "RAG_RERANK_ENABLED", True)
    monkeypatch.setattr(
        rerank_client, "_model_center_config", lambda tenant_id: sentinel
    )
    monkeypatch.setattr(rerank_client, "_env_config", lambda: object())

    assert rerank_client.resolve_config(tenant_id=1) is sentinel

    monkeypatch.setattr(settings, "RAG_RERANK_ENABLED", False)
    assert rerank_client.resolve_config(tenant_id=1) is None


def test_rerank_config_builds_dashscope_native_url():
    config = rerank_client._config_from_parts(
        api_base=(
            "https://ws.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        ),
        api_key="secret",
        model="qwen3.7-text-rerank",
        timeout=8.0,
        source="model_center",
    )

    assert config is not None
    assert config.protocol == "dashscope"
    assert config.api_url == (
        "https://ws.cn-beijing.maas.aliyuncs.com/api/v1"
        "/services/rerank/text-rerank/text-rerank"
    )


def test_rerank_config_resolves_tenant_from_kb(monkeypatch):
    from app.db import session as db_session
    from app.services import ai_model_service

    captured = {}

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(settings, "RAG_RERANK_ENABLED", True)
    monkeypatch.setattr(db_session, "SessionLocal", lambda: _Session())
    monkeypatch.setattr(
        ai_model_service, "kb_tenant_id", lambda db, kb_id: 7
    )
    monkeypatch.setattr(
        rerank_client,
        "resolve_config",
        lambda *, tenant_id=None: captured.update(tenant_id=tenant_id) or "cfg",
    )

    assert milvus_client._resolve_rerank_config(15) == "cfg"
    assert captured["tenant_id"] == 7


# ── 真实 Milvus 集成 ───────────────────────────────────────────────────────

pymilvus = pytest.importorskip("pymilvus", reason="未安装 pymilvus")
TEST_URI = os.environ.get("TEST_MILVUS_URI", settings.MILVUS_URI or "")
TEST_COLLECTION = f"enjiu_hybrid_audit_{os.getpid()}"
DIM = 8
_QUERY_VECTOR = [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]


def _vec(index: int) -> list[float]:
    vector = [0.0] * DIM
    vector[index] = 1.0
    return vector


@pytest.fixture(scope="module")
def hybrid_env():
    if not TEST_URI:
        pytest.skip("没有配置 MILVUS_URI / TEST_MILVUS_URI")
    try:
        client = pymilvus.MilvusClient(uri=TEST_URI, timeout=8)
        client.list_collections()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"测试 Milvus 不可达（{TEST_URI}）：{exc}")

    saved = (
        settings.MILVUS_URI,
        settings.MILVUS_COLLECTION,
        settings.EMBEDDING_DIM,
        settings.RAG_HYBRID_ENABLED,
        settings.RAG_HYBRID_CANDIDATE_K,
        settings.RAG_RERANK_ENABLED,
    )
    settings.MILVUS_URI = TEST_URI
    settings.MILVUS_COLLECTION = TEST_COLLECTION
    settings.EMBEDDING_DIM = DIM
    settings.RAG_HYBRID_ENABLED = True
    settings.RAG_HYBRID_CANDIDATE_K = 2
    settings.RAG_RERANK_ENABLED = False
    milvus_client._client = None
    milvus_client._collection_fields_cache.clear()
    try:
        if client.has_collection(TEST_COLLECTION):
            client.drop_collection(TEST_COLLECTION)
        milvus_client.ensure_collection(DIM)
        yield milvus_client
    finally:
        try:
            if client.has_collection(TEST_COLLECTION):
                client.drop_collection(TEST_COLLECTION)
        finally:
            (
                settings.MILVUS_URI,
                settings.MILVUS_COLLECTION,
                settings.EMBEDDING_DIM,
                settings.RAG_HYBRID_ENABLED,
                settings.RAG_HYBRID_CANDIDATE_K,
                settings.RAG_RERANK_ENABLED,
            ) = saved
            milvus_client._client = None
            milvus_client._collection_fields_cache.clear()
            client.close()


def _row(task_id: str, tenant: int, text: str, vector: list[float]) -> dict:
    return {
        **milvus_client.build_row(
            kb_id=1,
            task_id=task_id,
            filename=f"{task_id}.txt",
            media_type="document",
            content_kind="text",
            chunk_index=0,
            start_ms=0,
            end_ms=0,
            text=text,
            tenant_id=tenant,
            owner_id=tenant,
            visibility="PUBLIC_TENANT",
        ),
        "vector": vector,
    }


def test_milvus_hybrid_search_and_sparse_permission_filter(hybrid_env):
    from app.services.permission_service import PermissionContext

    hybrid_env.insert_rows(
        [
            _row("dense-top", 1, "苹果香蕉葡萄", _vec(0)),
            _row(
                "dense-second",
                1,
                "橘子西瓜",
                [0.99, 0.01, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            ),
            _row(
                "sparse-similar",
                1,
                "混合检索 sparse 通道验证",
                [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            ),
            _row(
                "other-tenant",
                2,
                "混合检索 sparse 通道验证",
                [0.8, 0.6, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            ),
        ]
    )
    hybrid_env._get_client().flush(TEST_COLLECTION)
    permission = PermissionContext(user_id=1, tenant_id=1).milvus_prefilter()

    deadline = time.monotonic() + 8.0
    records = []
    while True:
        records = hybrid_env.search(
            _QUERY_VECTOR,
            top_k=2,
            permission=permission,
            query_text="sparse",
        )
        if any(r["task_id"] == "sparse-similar" for r in records):
            break
        if time.monotonic() >= deadline:
            break

    # 纯向量 top2 是 dense-top / dense-second；混合检索让只在稀疏通道命中的
    # sparse-similar 挤进 top2，证明 BM25 通道确实参与了召回与排序
    ids = [record["task_id"] for record in records]
    assert "sparse-similar" in ids, records
    # 稀疏通道与向量通道用同一份权限表达式，别的租户即使关键词相同也不能出现
    assert "other-tenant" not in ids
    # 只在稀疏通道命中的记录用库里的向量现算余弦，保证 score 仍可与阈值比较
    sparse_record = next(
        record for record in records if record["task_id"] == "sparse-similar"
    )
    assert sparse_record["score"] == pytest.approx(0.8, abs=0.05)

    # 不传 query_text 时退回纯向量：sparse-similar 不在 dense top2 里
    dense_only = hybrid_env.search(
        _QUERY_VECTOR, top_k=2, permission=permission
    )
    assert [record["task_id"] for record in dense_only] == [
        "dense-top",
        "dense-second",
    ]


def test_milvus_collection_rebuilt_with_sparse_field(hybrid_env):
    client = hybrid_env._get_client()
    fields = {
        item["name"]
        for item in client.describe_collection(TEST_COLLECTION).get("fields", [])
    }
    assert {"text", "sparse", "vector"} <= fields
