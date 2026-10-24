"""2026-10-14 审计修复批次的回归测试（A/B 组）。

每条对应一个已修复缺陷，锁住行为避免回退：
A1  失败节点容错后，下游引用解析为空值（而不是 VARIABLE_NOT_FOUND）
A2  code 节点输出按声明裁剪 + 类型强转，转失败给 CODE_OUTPUT_ERROR
A3  LLM 空提示词归类 LLM_CONFIG_ERROR
A4  不可重试名单单一来源，且覆盖确定性配置错误、不误伤模型抖动类
A5  单节点试跑用节点 timeout（不再写死 180s）
B2  list_operator 一码拆三（输入非列表 / 运算符不支持）
B3  iteration 超 1000 项截断补告警与元数据
"""
import asyncio
import time

import pytest

from app.core.workflow_engine import LangGraphEngine, parse_graph
from app.core.workflow_engine import runner as wf_runner
from app.core.workflow_engine import executors as executors_pkg
from app.core.workflow_engine.errors import (
    NON_RETRYABLE_CODES,
    ClassifiedError,
    ErrorCode,
)
from app.core.workflow_engine.executors import get_executor
from app.core.workflow_engine.executors.base import NodeExecutionResult
from app.core.workflow_engine.executors.code import CodeExecutor
from app.core.workflow_engine.executors.iteration import IterationExecutor
from app.core.workflow_engine.executors.list_operator import ListOperatorExecutor
from tests.workflow.conftest import make_dsl, make_edge, make_node, run_graph
from tests.workflow.test_executors import build_ctx, build_node


# ── A1：失败节点容错后，下游引用解析为空值 ────────────────────────────
@pytest.mark.asyncio
async def test_continue_on_error_downstream_reads_failed_output():
    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_bad", "code", {
                "language": "python3",
                "code": "def main(variables):\n    raise RuntimeError('kaboom')\n",
                "continue_on_error": True,
            }),
            # 下游直接引用失败节点的输出：修复前会 VARIABLE_NOT_FOUND，现在解析为空值
            make_node("end_1", "end", {"outputs": [{"name": "out", "value": "{{#code_bad.x#}}"}]}),
        ],
        [
            make_edge("start_1", "code_bad"),
            make_edge("code_bad", "end_1"),
        ],
    )
    result, _ = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.outputs == {"out": None}


@pytest.mark.asyncio
async def test_continue_on_error_downstream_empty_langgraph():
    """默认引擎（LangGraph）同样生效：失败节点容错后下游引用解析为空值。"""
    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_bad", "code", {
                "language": "python3",
                "code": "def main(variables):\n    raise RuntimeError('kaboom')\n",
                "continue_on_error": True,
            }),
            make_node("end_1", "end", {"outputs": [{"name": "out", "value": "{{#code_bad.x#}}"}]}),
        ],
        [
            make_edge("start_1", "code_bad"),
            make_edge("code_bad", "end_1"),
        ],
    )
    result = await LangGraphEngine(parse_graph(dsl), {}, run_id="lg-a1").run()
    assert result.status == "succeeded"
    assert result.outputs == {"out": None}


@pytest.mark.asyncio
async def test_continue_on_error_legacy_test_still_passes():
    """既有的容错测试（下游不引用失败节点）行为保持不变。"""
    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_bad", "code", {
                "language": "python3",
                "code": "def main(variables):\n    raise RuntimeError('kaboom')\n",
                "continue_on_error": True,
            }),
            make_node("template_1", "template", {"template": "ok", "variables": []}),
            make_node("end_1", "end", {"outputs": [{"name": "out", "value": "{{#template_1.output#}}"}]}),
        ],
        [
            make_edge("start_1", "code_bad"),
            make_edge("code_bad", "template_1"),
            make_edge("template_1", "end_1"),
        ],
    )
    result, _ = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.outputs == {"out": "ok"}


# ── A2：code 输出契约 ─────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_code_node_outputs_filtered_and_coerced():
    node = build_node("c", "code", {
        "language": "python3",
        "code": "def main(variables):\n    return {'a': '123', 'b': 42, 'secret': 'x'}\n",
        "outputs": [{"name": "a", "type": "string"}, {"name": "b", "type": "number"}],
    })
    result = await CodeExecutor().execute(build_ctx(node))
    # 'secret' 未声明 → 裁剪；'a' 保持 string；'b' number 强转后仍是整数
    assert result.outputs == {"a": "123", "b": 42}


@pytest.mark.asyncio
async def test_code_node_output_coercion_fails_with_code_output_error():
    node = build_node("c", "code", {
        "language": "python3",
        "code": "def main(variables):\n    return {'n': 'not-a-number'}\n",
        "outputs": [{"name": "n", "type": "number"}],
    })
    with pytest.raises(ClassifiedError) as exc:
        await CodeExecutor().execute(build_ctx(node))
    assert exc.value.code == ErrorCode.CODE_OUTPUT_ERROR


@pytest.mark.asyncio
async def test_code_node_without_declared_outputs_passthrough():
    node = build_node("c", "code", {
        "language": "python3",
        "code": "def main(variables):\n    return {'a': 1, 'b': 2}\n",
    })
    result = await CodeExecutor().execute(build_ctx(node))
    # 未声明契约 → 原样透传（兼容老工作流）
    assert result.outputs == {"a": 1, "b": 2}


# ── A3：LLM 空提示词归类 LLM_CONFIG_ERROR ─────────────────────────────
@pytest.mark.asyncio
async def test_llm_empty_prompt_is_config_error():
    executor = get_executor("llm")
    node = build_node("llm_1", "llm", {
        "provider": "custom",
        "model": "x",
        "api_key": "k",
        "api_base": "http://127.0.0.1:9/v1",
        "system_prompt": "",
        "prompt": "",
    })
    with pytest.raises(ClassifiedError) as exc:
        await executor.execute(build_ctx(node))
    assert exc.value.code == ErrorCode.LLM_CONFIG_ERROR
    assert "提示词为空" in exc.value.message


# ── A4：不可重试名单单一来源 ──────────────────────────────────────────
def test_non_retryable_codes_single_source():
    # 确定性配置/结构错误 → 不可重试
    for code in (
        ErrorCode.TOOL_AUTH_FAILED,
        ErrorCode.TOOL_INVALID_REQUEST,
        ErrorCode.UNSUPPORTED_FILE_TYPE,
        ErrorCode.NODE_DISABLED,
        ErrorCode.VARIABLE_ASSIGN_TARGET_NOT_DECLARED,
        ErrorCode.TEMPLATE_SYNTAX_ERROR,
        ErrorCode.CODE_OUTPUT_ERROR,
        ErrorCode.LIST_OPERATOR_INPUT_NOT_LIST,
        ErrorCode.LIST_OPERATOR_UNSUPPORTED_OPERATOR,
        ErrorCode.LIST_OPERATOR_SORT_TYPE_ERROR,
    ):
        assert code in NON_RETRYABLE_CODES, f"{code} 应在不可重试名单里"
    # 模型输出抖动类 → 保持可重试（重试可能有效）
    assert ErrorCode.CLASSIFICATION_PARSE_FAILED not in NON_RETRYABLE_CODES
    # 参数提取的两个码是「输入文本 + Schema」决定的确定性结果（temperature=0），
    # 2026-10 缺陷修复后归入不可重试：旧行为下重试还会把「必填缺失」改判成
    # 「成功返回空串」，比多花 token 更糟（见 test_extractor_fixes.py）
    assert ErrorCode.EXTRACTION_SCHEMA_MISMATCH in NON_RETRYABLE_CODES
    assert ErrorCode.REQUIRED_PARAM_MISSING in NON_RETRYABLE_CODES


# ── A5：单节点试跑用节点 timeout ──────────────────────────────────────
@pytest.mark.asyncio
async def test_node_test_run_uses_node_timeout(monkeypatch):
    class SlowExecutor:
        node_type = "code"

        async def execute(self, ctx):
            await asyncio.sleep(5)
            return NodeExecutionResult(outputs={})

    monkeypatch.setattr(wf_runner, "get_executor", lambda node_type: SlowExecutor())
    t0 = time.monotonic()
    with pytest.raises(TimeoutError) as exc:
        await wf_runner.test_node("code", {"timeout": 1}, {})
    elapsed = time.monotonic() - t0
    assert elapsed < 3, f"试跑应按节点 timeout=1 提前超时，实际 {elapsed:.1f}s"
    assert "1" in str(exc.value)  # 文案带实际超时秒数，而不是写死的 180


# ── B2：list_operator 一码拆三 ────────────────────────────────────────
@pytest.mark.asyncio
async def test_list_operator_input_not_list():
    node = build_node("lo", "list_operator", {"input": "notalist"})
    with pytest.raises(ClassifiedError) as exc:
        await ListOperatorExecutor().execute(build_ctx(node))
    assert exc.value.code == ErrorCode.LIST_OPERATOR_INPUT_NOT_LIST


@pytest.mark.asyncio
async def test_list_operator_unsupported_operator():
    node = build_node("lo", "list_operator", {
        "input": [1, 2, 3],
        "filter": {"operator": "zzz", "field": "", "value": 1},
    })
    with pytest.raises(ClassifiedError) as exc:
        await ListOperatorExecutor().execute(build_ctx(node))
    assert exc.value.code == ErrorCode.LIST_OPERATOR_UNSUPPORTED_OPERATOR


# ── B3：iteration 超限截断补告警与元数据 ──────────────────────────────
@pytest.mark.asyncio
async def test_iteration_truncation_reports_metadata(monkeypatch):
    from app.core.workflow_engine.executors import iteration as iteration_module

    monkeypatch.setattr(iteration_module, "_MAX_ITEMS", 3)
    logs: list[tuple] = []
    node = build_node("it", "iteration", {
        "items": [1, 2, 3, 4, 5],
        "subgraph": make_dsl(
            [make_node("s", "start"), make_node("e", "end")],
            [make_edge("s", "e")],
        ),
        "concurrency": 1,
        "timeout": 10,
        "error_policy": "terminate",
    })
    ctx = build_ctx(node)
    ctx.emit_log = lambda *args: logs.append(args)
    result = await IterationExecutor().execute(ctx)

    assert result.outputs["count"] == 3
    assert result.metadata["truncated"] is True
    assert result.metadata["input_items"] == 5
    assert any("超过上限" in (msg or "") for (_lvl, msg) in logs)
