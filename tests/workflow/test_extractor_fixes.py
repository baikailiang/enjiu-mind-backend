"""
参数提取节点缺陷修复的回归测试（对应《参数提取节点-测试用例与真机验证报告》D1–D10）。

这些用例是「修复前必失败、修复后必通过」的那一批，覆盖：
- D1/D9 必填字段拿到空值不再静默成功
- D2 默认超时/输出上限放宽
- D3 模型超时归类为 LLM_TIMEOUT 且文案带模型名
- D4 发布校验复用运行时的 Schema 规则（重复名/非法类型）
- D5 失败节点也要带出 token 用量
- D6 提取类确定性错误不重试
- D8 数组元素类型约束
- D10 变量树标记可选字段「可能缺失」
"""
import asyncio
import json

import httpx
import pytest

from app.core.workflow_engine import WorkflowDSLError, node_output_schema, parse_graph
from app.core.workflow_engine.errors import NON_RETRYABLE_CODES, ClassifiedError, ErrorCode
from app.core.workflow_engine.executors import ParameterExtractorExecutor
from app.core.workflow_engine.executors.base import NodeExecutionResult, TokenUsage
from app.core.workflow_engine import runner as wf_runner
from app.core.workflow_engine.variables import VariablePool
from tests.workflow.conftest import make_dsl, make_edge, make_node
from tests.workflow.test_executors import build_ctx, build_node


def _extractor_node(fields: list[dict], text: str = "帮我查一下订单 A-1024，金额 88.5 元，已发货"):
    return build_node("p", "parameter_extractor", {
        "provider": "custom", "model": "m", "api_base": "http://mock.local/v1", "api_key": "k",
        "input": text,
        "fields": fields,
    })


def _mock_llm(monkeypatch, payload: str):
    """让 chat_completion 走 MockTransport 返回固定文本（usage 固定 5+2）。"""
    import app.core.workflow_engine.executors.llm as llm_mod

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
        "choices": [{"message": {"content": payload}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }))

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)


async def _run(node) -> NodeExecutionResult:
    return await ParameterExtractorExecutor().execute(build_ctx(node, VariablePool()))


# ============================================================
# D1 / D9：必填字段拿到空值不能算「提取成功」
# ============================================================
@pytest.mark.asyncio
@pytest.mark.parametrize("payload, ftype", [
    ('{"order_id": ""}', "string"),
    ('{"order_id": "   "}', "string"),
    ('{"order_id": []}', "array"),
    ('{"order_id": {}}', "array"),
    ('{"order_id": null}', "string"),
])
async def test_required_blank_value_is_missing(monkeypatch, payload, ftype):
    _mock_llm(monkeypatch, payload)
    node = _extractor_node([{"name": "order_id", "type": ftype, "required": True}])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    assert exc_info.value.code == ErrorCode.REQUIRED_PARAM_MISSING


@pytest.mark.asyncio
async def test_required_boolean_null_is_missing(monkeypatch):
    """模型按提示词输出 null = 未提及 → 缺失（三态）。"""
    _mock_llm(monkeypatch, '{"need_invoice": null, "_missing": ["need_invoice"]}')
    node = _extractor_node([{"name": "need_invoice", "type": "boolean", "required": True}])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    assert exc_info.value.code == ErrorCode.REQUIRED_PARAM_MISSING
    assert "need_invoice" in exc_info.value.detail["self_reported"] or (
        "need_invoice" in exc_info.value.detail["missing"]
    )


@pytest.mark.asyncio
async def test_required_boolean_false_self_reported_missing(monkeypatch):
    """模型兜底吐了 false，但自报「原文没提到」→ 仍判缺失（D1 最危险形态）。"""
    _mock_llm(monkeypatch, '{"need_invoice": false, "_missing": ["need_invoice"]}')
    node = _extractor_node([{"name": "need_invoice", "type": "boolean", "required": True}])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    assert exc_info.value.code == ErrorCode.REQUIRED_PARAM_MISSING


@pytest.mark.asyncio
async def test_required_boolean_explicit_false_is_valid(monkeypatch):
    """客户明确说「不需要」时 false 必须保留，不能被当成缺失。"""
    _mock_llm(monkeypatch, '{"need_invoice": false, "_missing": []}')
    node = _extractor_node([{"name": "need_invoice", "type": "boolean", "required": True}])
    result = await _run(node)
    assert result.outputs == {"need_invoice": False}


@pytest.mark.asyncio
async def test_optional_empty_string_kept(monkeypatch):
    """可选字段提取到空值是合法结果，不能被误判成缺失。"""
    _mock_llm(monkeypatch, '{"order_id": "A1", "memo": ""}')
    node = _extractor_node([
        {"name": "order_id", "type": "string", "required": True},
        {"name": "memo", "type": "string"},
    ])
    result = await _run(node)
    assert result.outputs == {"order_id": "A1", "memo": ""}


# ============================================================
# D4：配置校验（与发布阶段共用一套规则）
# ============================================================
@pytest.mark.asyncio
async def test_duplicate_field_name_rejected(monkeypatch):
    _mock_llm(monkeypatch, '{"order_id": "A123"}')
    node = _extractor_node([
        {"name": "order_id", "type": "string"},
        {"name": "order_id", "type": "number"},
    ])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    assert exc_info.value.code == ErrorCode.EXTRACTION_SCHEMA_MISMATCH
    assert "重复" in exc_info.value.message


@pytest.mark.asyncio
async def test_unsupported_field_type_rejected(monkeypatch):
    _mock_llm(monkeypatch, "{}")
    node = _extractor_node([{"name": "detail", "type": "object"}])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    assert "不受支持" in exc_info.value.message
    # D7：配置类错误也要有排错建议
    assert exc_info.value.suggestion


def test_publish_rejects_duplicate_field_name():
    dsl = make_dsl(
        [
            make_node("s", "start"),
            make_node("p", "parameter_extractor", {
                "input": "{{#s.q#}}",
                "fields": [{"name": "a", "type": "string"}, {"name": "a", "type": "number"}],
            }),
            make_node("e", "end"),
        ],
        [make_edge("s", "p"), make_edge("p", "e")],
    )
    with pytest.raises(WorkflowDSLError, match="重复"):
        parse_graph(dsl)
    # 草稿保存仍然宽松：允许没配完，不能因此把自动保存卡死
    parse_graph(dsl, require_node_config=False)


def test_publish_rejects_unsupported_field_type():
    dsl = make_dsl(
        [
            make_node("s", "start"),
            make_node("p", "parameter_extractor", {
                "input": "{{#s.q#}}",
                "fields": [{"name": "amount", "type": "integer"}],
            }),
            make_node("e", "end"),
        ],
        [make_edge("s", "p"), make_edge("p", "e")],
    )
    with pytest.raises(WorkflowDSLError, match="不受支持"):
        parse_graph(dsl)


# ============================================================
# D8：数组元素类型
# ============================================================
@pytest.mark.asyncio
async def test_array_item_type_coerced(monkeypatch):
    _mock_llm(monkeypatch, '{"ids": [1, 2, 3]}')
    node = _extractor_node([{"name": "ids", "type": "array", "item_type": "string"}])
    result = await _run(node)
    assert result.outputs == {"ids": ["1", "2", "3"]}


@pytest.mark.asyncio
async def test_array_item_type_mismatch_raises(monkeypatch):
    """声明 array<string> 却拿到对象数组 → 明确报错，而不是静默放行。"""
    _mock_llm(monkeypatch, '{"items": [{"name": "打印机", "quantity": 2}]}')
    node = _extractor_node([{"name": "items", "type": "array", "item_type": "string"}])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    assert exc_info.value.code == ErrorCode.EXTRACTION_SCHEMA_MISMATCH
    assert "元素" in exc_info.value.message


@pytest.mark.asyncio
async def test_array_object_item_type_accepts_objects(monkeypatch):
    _mock_llm(monkeypatch, '{"items": [{"name": "打印机", "quantity": 2}]}')
    node = _extractor_node([{"name": "items", "type": "array", "item_type": "object"}])
    result = await _run(node)
    assert result.outputs["items"][0]["name"] == "打印机"


def test_item_type_only_for_array():
    dsl = make_dsl(
        [
            make_node("s", "start"),
            make_node("p", "parameter_extractor", {
                "input": "{{#s.q#}}",
                "fields": [{"name": "a", "type": "string", "item_type": "string"}],
            }),
            make_node("e", "end"),
        ],
        [make_edge("s", "p"), make_edge("p", "e")],
    )
    with pytest.raises(WorkflowDSLError, match="不是数组"):
        parse_graph(dsl)


# ============================================================
# D5：失败也要带出 token 用量
# ============================================================
@pytest.mark.asyncio
async def test_failed_extraction_carries_usage(monkeypatch):
    _mock_llm(monkeypatch, '{"order_id": ""}')
    node = _extractor_node([{"name": "order_id", "type": "string", "required": True}])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    usage = getattr(exc_info.value, "usage", None)
    assert usage is not None and usage.total_tokens == 7


@pytest.mark.asyncio
async def test_node_test_reports_tokens_on_failure(monkeypatch):
    """单节点试跑：失败返回里 total_tokens 不再是 0（真实推理过就有成本）。"""

    class FailingExecutor:
        node_type = "parameter_extractor"

        async def execute(self, ctx):
            exc = ClassifiedError(
                ErrorCode.REQUIRED_PARAM_MISSING,
                "必填参数缺失：order_id",
                usage=TokenUsage(prompt_tokens=328, completion_tokens=40),
            )
            raise exc

        def branch_taken(self, node, result):  # pragma: no cover
            return None

    monkeypatch.setattr(wf_runner, "get_executor", lambda node_type: FailingExecutor())
    result = await wf_runner.test_node("parameter_extractor", {"fields": [{"name": "order_id"}]}, {})
    assert result["status"] == "failed"
    assert result["total_tokens"] == 368
    assert result["error_code"] == ErrorCode.REQUIRED_PARAM_MISSING


# ============================================================
# D6：确定性错误不重试
# ============================================================
def test_extraction_codes_are_non_retryable():
    assert ErrorCode.REQUIRED_PARAM_MISSING in NON_RETRYABLE_CODES
    assert ErrorCode.EXTRACTION_SCHEMA_MISMATCH in NON_RETRYABLE_CODES
    # 模型抖动类保持可重试
    assert ErrorCode.LLM_API_ERROR not in NON_RETRYABLE_CODES
    assert ErrorCode.LLM_EMPTY_RESPONSE not in NON_RETRYABLE_CODES


# ============================================================
# D3：模型超时归类与文案
# ============================================================
@pytest.mark.asyncio
async def test_llm_timeout_classified_with_model_name(monkeypatch):
    import app.core.workflow_engine.executors.llm as llm_mod

    real_client = httpx.AsyncClient

    def raise_timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=httpx.MockTransport(raise_timeout), *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)
    node = _extractor_node(
        [{"name": "order_id", "type": "string", "required": True}],
    )
    with pytest.raises(ClassifiedError) as exc_info:
        await _run(node)
    exc = exc_info.value
    assert exc.code == ErrorCode.LLM_TIMEOUT
    # 文案要能说明「是谁、等了多久」，而不是一句空的「HTTP 请求超时：」
    assert "m" in exc.message and "s" in exc.message
    assert exc.suggestion


# ============================================================
# D10：变量树标记可选字段
# ============================================================
def test_optional_field_marked_may_be_missing():
    dsl = parse_graph(make_dsl(
        [
            make_node("s", "start"),
            make_node("p", "parameter_extractor", {
                "input": "{{#s.q#}}",
                "fields": [
                    {"name": "order_id", "type": "string", "required": True},
                    {"name": "refund_amount", "type": "number"},
                ],
            }),
            make_node("e", "end"),
        ],
        [make_edge("s", "p"), make_edge("p", "e")],
    ))
    schema = {v["name"]: v for v in node_output_schema(dsl.node("p"))}
    assert "may_be_missing" not in schema["order_id"]
    assert schema["refund_amount"]["may_be_missing"] == "true"


# ============================================================
# D2：默认超时/输出上限
# ============================================================
@pytest.mark.asyncio
async def test_default_timeout_and_max_tokens(monkeypatch):
    """不传 timeout/max_tokens 时按 300s / 2048 走（旧版是 60s / 512，且界面不可改）。"""
    import app.core.workflow_engine.executors.llm as llm_mod

    captured = {}
    real_chat = llm_mod.chat_completion

    async def spy(cfg, messages, **kwargs):
        captured.update(kwargs)
        return await real_chat(cfg, messages, **kwargs)

    monkeypatch.setattr(
        "app.core.workflow_engine.executors.extractor.chat_completion", spy
    )
    _mock_llm(monkeypatch, '{"order_id": "A1"}')
    node = _extractor_node([{"name": "order_id", "type": "string", "required": True}])
    await _run(node)
    assert captured["max_tokens"] == 2048
    # 留给外层 wait_for 的余量：LLM 层要比节点超时早一点点触发，才能给出带模型名的错误
    assert captured["timeout"] == pytest.approx(299.0)


def test_extractor_node_default_timeout_matches_executor():
    """节点级默认超时（engine 侧）必须 ≥ 提取器自己的默认值，否则永远报 NODE_TIMEOUT。"""
    from app.core.workflow_engine.engine import NODE_TYPE_DEFAULT_TIMEOUT
    from app.core.workflow_engine.executors.extractor import _DEFAULT_TIMEOUT

    assert NODE_TYPE_DEFAULT_TIMEOUT["parameter_extractor"] >= _DEFAULT_TIMEOUT


@pytest.mark.asyncio
async def test_truncated_output_is_logged(monkeypatch):
    """finish_reason=length 时要有明确日志，而不是只报「无法解析为 JSON」。"""
    import app.core.workflow_engine.executors.llm as llm_mod

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
        "choices": [{"message": {"content": '{"order_id": "A1"'}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }))

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)
    node = _extractor_node([{"name": "order_id", "type": "string"}])
    ctx = build_ctx(node, VariablePool())
    logs: list[tuple] = []
    ctx.emit_log = lambda level, message, data=None: logs.append((level, message))  # type: ignore[method-assign]
    with pytest.raises(ClassifiedError):
        await ParameterExtractorExecutor().execute(ctx)
    assert any(level == "warn" and "max_tokens" in message for level, message in logs)


def test_llm_timeout_code_exists():
    """错误码是稳定契约，前端/告警按它分流，改名要同步。"""
    assert ErrorCode.LLM_TIMEOUT == "LLM_TIMEOUT"


# ============================================================
# D2 追加：默认关闭模型思考（长值提取超时的真正元凶）
# ============================================================
@pytest.mark.asyncio
async def test_thinking_budget_is_bounded_by_default(monkeypatch):
    """默认「快速」档：思考预算 4096，避免不设上限的思考把长值提取拖到几分钟。"""
    import app.core.workflow_engine.executors.llm as llm_mod

    captured = {}
    real_chat = llm_mod.chat_completion

    async def spy(cfg, messages, **kwargs):
        captured.update(kwargs)
        return await real_chat(cfg, messages, **kwargs)

    monkeypatch.setattr("app.core.workflow_engine.executors.extractor.chat_completion", spy)
    _mock_llm(monkeypatch, '{"order_id": "A1"}')
    node = _extractor_node([{"name": "order_id", "type": "string"}])
    await _run(node)
    assert captured["extra_body"] == {"enable_thinking": True, "thinking_budget": 4096}


@pytest.mark.asyncio
async def test_thinking_level_respected(monkeypatch):
    import app.core.workflow_engine.executors.llm as llm_mod

    captured = {}
    real_chat = llm_mod.chat_completion

    async def spy(cfg, messages, **kwargs):
        captured.update(kwargs)
        return await real_chat(cfg, messages, **kwargs)

    monkeypatch.setattr("app.core.workflow_engine.executors.extractor.chat_completion", spy)
    _mock_llm(monkeypatch, '{"order_id": "A1"}')
    node = _extractor_node([{"name": "order_id", "type": "string"}])
    node.data["thinking"] = "off"
    await _run(node)
    assert captured["extra_body"] == {"enable_thinking": False}


@pytest.mark.asyncio
async def test_thinking_param_rejected_falls_back(monkeypatch):
    """模型/网关不接受思考开关（400）时，摘掉参数重试一次，不能因此失败。"""
    import app.core.workflow_engine.executors.llm as llm_mod

    real_client = httpx.AsyncClient
    calls: list[dict] = []

    def handler(request):
        body = json.loads(request.content.decode())
        calls.append(body)
        if "enable_thinking" in body:
            return httpx.Response(400, json={"error": {"message": "enable_thinking not supported"}})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"order_id": "A1"}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        })

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=httpx.MockTransport(handler), *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)
    node = _extractor_node([{"name": "order_id", "type": "string"}])
    result = await _run(node)
    assert result.outputs == {"order_id": "A1"}
    assert len(calls) == 2 and "enable_thinking" in calls[0] and "enable_thinking" not in calls[1]
