"""知识库检索节点的错误码必须「一案一码」，不能把所有 ValueError 都归成「库不存在」。

缺陷（真机验证 D1）：`classify()` 里 knowledge_retrieval 的兜底只有一条
`isinstance(exc, ValueError) -> KNOWLEDGE_BASE_NOT_FOUND`，于是

- 「知识库检索节点 X 的检索语句为空」→ 提示「确认知识库 ID 存在且未删除」
- 「kb_id 非法：'abc'」→ 同上

用户拿着一个完全正确的库 ID 反复核对，而真正的原因（没填检索语句 / 变量解析成空）
一个字都没提。这里把四种失败分开钉住：

| 失败 | 码 |
| --- | --- |
| 库不存在 / 已删除 / 调用方不可见 | KNOWLEDGE_BASE_NOT_FOUND |
| kb_id 缺失或非法 | KNOWLEDGE_CONFIG_INVALID |
| 检索语句为空 | RETRIEVAL_QUERY_EMPTY |
| 调用方身份缺失（无法按可见范围过滤） | KNOWLEDGE_ACCESS_DENIED |
| 向量服务 / Milvus 等检索链路异常 | RETRIEVAL_ERROR |
"""
import pytest

from app.core.workflow_engine import runner
from app.core.workflow_engine.errors import (
    ErrorCode,
    KnowledgeBaseUnavailable,
    NON_RETRYABLE_CODES,
    classify,
)


# ── 1. 类型优先：库不可见 → NOT_FOUND ────────────────────────────────────────

def test_kb_unavailable_maps_to_not_found():
    info = classify(KnowledgeBaseUnavailable("知识库 42 不存在或已删除"), "knowledge_retrieval")
    assert info.code == ErrorCode.KNOWLEDGE_BASE_NOT_FOUND
    # 建议文案要能覆盖「库在，但我看不见」这一档，否则用户只会去核对 ID
    assert "可见范围" in info.suggestion


# ── 2. 配置类 ValueError 不再被误判成「库不存在」 ───────────────────────────

def test_empty_query_value_error_is_not_reported_as_missing_kb():
    info = classify(
        ValueError("知识库检索节点 kb_1 的检索语句为空"), "knowledge_retrieval"
    )
    assert info.code == ErrorCode.RETRIEVAL_ERROR  # 兜底是「检索链路异常」，不是「库不存在」
    assert info.code != ErrorCode.KNOWLEDGE_BASE_NOT_FOUND


def test_retrieval_chain_failure_keeps_retrieval_error():
    info = classify(
        RuntimeError("向量检索组件不可用（haystack/milvus 未安装或配置缺失）"),
        "knowledge_retrieval",
    )
    assert info.code == ErrorCode.RETRIEVAL_ERROR
    assert "向量模型" in info.suggestion


# ── 3. 执行器主动抛的预分类错误：试跑接口原样回传 ───────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data, expected",
    [
        ({"kb_id": None, "query": "退款"}, ErrorCode.KNOWLEDGE_CONFIG_INVALID),
        ({"query": "退款"}, ErrorCode.KNOWLEDGE_CONFIG_INVALID),
        ({"kb_id": "abc", "query": "退款"}, ErrorCode.KNOWLEDGE_CONFIG_INVALID),
        ({"kb_id": 0, "query": "退款"}, ErrorCode.KNOWLEDGE_CONFIG_INVALID),
        # 检索语句为空在 _check_kb 之前就返回，因此不需要真实库/向量服务
        ({"kb_id": 1, "query": "   "}, ErrorCode.RETRIEVAL_QUERY_EMPTY),
    ],
)
async def test_node_test_reports_precise_config_codes(data, expected):
    result = await runner.test_node("knowledge_retrieval", data, {})
    assert result["status"] == "failed"
    assert result["error_code"] == expected


@pytest.mark.asyncio
async def test_empty_query_message_points_at_the_real_cause():
    result = await runner.test_node("knowledge_retrieval", {"kb_id": 1, "query": ""}, {})
    assert "检索语句为空" in result["error"]
    # 旧实现这里会提示「确认知识库 ID 存在且未删除」，完全带偏
    assert "知识库 ID" not in result["error_suggestion"]


# ── 4. 配置类错误重试无意义 ────────────────────────────────────────────────

def test_new_codes_are_non_retryable():
    for code in (
        ErrorCode.KNOWLEDGE_CONFIG_INVALID,
        ErrorCode.RETRIEVAL_QUERY_EMPTY,
        ErrorCode.KNOWLEDGE_ACCESS_DENIED,
        ErrorCode.KNOWLEDGE_BASE_NOT_FOUND,
    ):
        assert code in NON_RETRYABLE_CODES
