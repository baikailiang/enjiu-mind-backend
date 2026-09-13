"""阶段2：GraphEngine 调度语义测试（真实子进程 + MockTransport）。"""
import pytest

from app.core.workflow_engine import WorkflowDSLError
from tests.workflow.conftest import make_dsl, make_edge, make_node, run_graph


def _linear_dsl() -> dict:
    return make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "q", "type": "string", "required": True}]}, x=0),
            make_node("code_1", "code", {
                "language": "python3",
                "code": "def main(variables):\n    return {'v': len(variables['q'])}\n",
                "variables": [{"name": "q", "value": "{{#start_1.q#}}"}],
            }, x=200),
            make_node("template_1", "template", {
                "template": "长度={{ n }}",
                "variables": [{"name": "n", "value": "{{#code_1.v#}}"}],
            }, x=400),
            make_node("end_1", "end", {"outputs": [{"name": "result", "value": "{{#template_1.output#}}"}]}, x=600),
        ],
        [
            make_edge("start_1", "code_1"),
            make_edge("code_1", "template_1"),
            make_edge("template_1", "end_1"),
        ],
    )


@pytest.mark.asyncio
async def test_linear_graph_end_to_end():
    result, events = await run_graph(_linear_dsl(), {"q": "退款请求"})
    assert result.status == "succeeded"
    assert result.outputs == {"result": "长度=4"}
    assert result.total_tokens == 0
    started = events.node_ids_of("node.started")
    assert started == ["start_1", "code_1", "template_1", "end_1"]
    assert [s for s in result.node_states.values() if s.status == "completed"]
    assert result.node_states["code_1"].elapsed >= 0


@pytest.mark.asyncio
async def test_missing_required_input_fails_run():
    result, _ = await run_graph(_linear_dsl(), {})
    assert result.status == "failed"
    assert "必填" in (result.error or "")
    # 下游节点应全部被跳过
    assert result.node_states["code_1"].status == "skipped"
    assert result.node_states["end_1"].status == "skipped"


def _parallel_dsl() -> dict:
    return make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_a", "code", {
                "language": "python3",
                "code": "def main(variables):\n    return {'v': 'A', 'n': None}\n",
            }),
            make_node("code_b", "code", {
                "language": "python3",
                "code": "def main(variables):\n    return {'v': 'B'}\n",
            }),
            make_node("agg_1", "variable_aggregator", {"variables": ["{{#code_a.n#}}", "{{#code_a.v#}}", "{{#code_b.v#}}"]}),
            make_node("end_1", "end", {"outputs": [{"name": "chosen", "value": "{{#agg_1.output#}}"}]}),
        ],
        [
            make_edge("start_1", "code_a"),
            make_edge("start_1", "code_b"),
            make_edge("code_a", "agg_1"),
            make_edge("code_b", "agg_1"),
            make_edge("agg_1", "end_1"),
        ],
    )


@pytest.mark.asyncio
async def test_parallel_branches_converge():
    result, events = await run_graph(_parallel_dsl())
    assert result.status == "succeeded"
    # code_a.n 为 None 被跳过 → 命中 code_a.v
    assert result.outputs == {"chosen": "A"}
    assert result.node_states["code_a"].status == "completed"
    assert result.node_states["code_b"].status == "completed"


def _branch_dsl(input_num: int) -> tuple[dict, dict]:
    dsl = make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "num", "type": "number", "required": True}]}),
            make_node("branch_1", "if_else", {"cases": [
                {"id": "big", "logical": "and", "conditions": [
                    {"left": "{{#start_1.num#}}", "operator": "gt", "right": 5},
                ]},
            ]}),
            make_node("code_true", "code", {
                "language": "python3",
                "code": "def main(variables):\n    return {'path': 'big'}\n",
            }),
            make_node("code_false", "code", {
                "language": "python3",
                "code": "def main(variables):\n    return {'path': 'small'}\n",
            }),
            make_node("end_1", "end", {"outputs": [{"name": "path", "value": "{{#agg_1.output#}}"}]}),
            make_node("agg_1", "variable_aggregator", {"variables": ["{{#code_true.path#}}", "{{#code_false.path#}}"]}),
        ],
        [
            make_edge("start_1", "branch_1"),
            make_edge("branch_1", "code_true", handle="case-big"),
            make_edge("branch_1", "code_false", handle="else"),
            make_edge("code_true", "agg_1"),
            make_edge("code_false", "agg_1"),
            make_edge("agg_1", "end_1"),
        ],
    )
    return dsl, {"num": input_num}


@pytest.mark.asyncio
async def test_if_else_true_branch_skips_other():
    dsl, inputs = _branch_dsl(10)
    result, events = await run_graph(dsl, inputs)
    assert result.status == "succeeded"
    assert result.outputs == {"path": "big"}
    assert result.node_states["code_true"].status == "completed"
    assert result.node_states["code_false"].status == "skipped"


@pytest.mark.asyncio
async def test_if_else_else_branch():
    dsl, inputs = _branch_dsl(1)
    result, _ = await run_graph(dsl, inputs)
    assert result.status == "succeeded"
    assert result.outputs == {"path": "small"}
    assert result.node_states["code_true"].status == "skipped"
    assert result.node_states["code_false"].status == "completed"


def _failing_dsl(continue_on_error: bool) -> dict:
    data = {
        "language": "python3",
        "code": "def main(variables):\n    raise RuntimeError('kaboom')\n",
    }
    if continue_on_error:
        data["continue_on_error"] = True
    return make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_bad", "code", data),
            make_node("template_1", "template", {"template": "ok", "variables": []}),
            make_node("end_1", "end", {"outputs": [{"name": "out", "value": "{{#template_1.output#}}"}]}),
        ],
        [
            make_edge("start_1", "code_bad"),
            make_edge("code_bad", "template_1"),
            make_edge("template_1", "end_1"),
        ],
    )


@pytest.mark.asyncio
async def test_node_failure_aborts_run():
    result, events = await run_graph(_failing_dsl(continue_on_error=False))
    assert result.status == "failed"
    assert "kaboom" in (result.error or "")
    assert result.node_states["code_bad"].status == "failed"
    assert result.node_states["template_1"].status == "skipped"
    assert events.by_type("workflow.failed")


@pytest.mark.asyncio
async def test_continue_on_error_lets_run_finish():
    result, _ = await run_graph(_failing_dsl(continue_on_error=True))
    assert result.status == "succeeded"
    assert result.node_states["code_bad"].status == "failed"
    assert result.node_states["template_1"].status == "completed"
    assert result.outputs == {"out": "ok"}


@pytest.mark.asyncio
async def test_node_timeout_fails_node():
    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_slow", "code", {
                "language": "python3",
                "code": "import time\ndef main(variables):\n    time.sleep(5)\n    return {}\n",
                "timeout": 1,
            }),
            make_node("end_1", "end"),
        ],
        [make_edge("start_1", "code_slow"), make_edge("code_slow", "end_1")],
    )
    result, _ = await run_graph(dsl)
    assert result.status == "failed"
    assert "超时" in (result.error or "")


@pytest.mark.asyncio
async def test_multiple_end_nodes_merge_outputs():
    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_1", "code", {
                "language": "python3",
                "code": "def main(variables):\n    return {'v': 1}\n",
            }),
            make_node("end_a", "end", {"outputs": [{"name": "a", "value": "{{#code_1.v#}}"}]}),
            make_node("end_b", "end", {"outputs": [{"name": "b", "value": 2}]}),
        ],
        [
            make_edge("start_1", "code_1"),
            make_edge("code_1", "end_a"),
            make_edge("code_1", "end_b"),
        ],
    )
    result, _ = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.outputs == {"a": 1, "b": 2}


@pytest.mark.asyncio
async def test_cycle_graph_rejected_before_run():
    dsl = make_dsl(
        [make_node("s", "start"), make_node("c", "code", {"code": "x"}), make_node("e", "end")],
        [make_edge("s", "c"), make_edge("c", "c"), make_edge("c", "e")],
    )
    from app.core.workflow_engine import parse_graph

    with pytest.raises(WorkflowDSLError):
        parse_graph(dsl)


@pytest.mark.asyncio
async def test_disconnected_node_is_skipped():
    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("end_1", "end", {"outputs": []}),
            make_node("lonely", "code", {"code": "def main(v):\n    return {}\n"}),
        ],
        [make_edge("start_1", "end_1")],
    )
    result, _ = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.node_states["lonely"].status == "skipped"


@pytest.mark.asyncio
async def test_llm_streaming_delta_events_end_to_end(monkeypatch):
    """整图流式：LLM 节点的增量应通过 NODE_DELTA 事件冒泡到引擎事件流。"""
    import httpx

    from app.core.workflow_engine.executors import llm as llm_mod

    sse = (
        'data: {"choices": [{"delta": {"content": "你"}}]}\n\n'
        'data: {"choices": [{"delta": {"content": "好"}}]}\n\n'
        'data: {"choices": [{"delta": {}, "finish_reason": "stop"}],'
        ' "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=sse))
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)

    dsl = make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "q", "type": "string"}]}),
            make_node("llm_1", "llm", {
                "provider": "custom", "model": "m", "api_base": "http://mock.local/v1",
                "api_key": "k", "prompt": "{{#start_1.q#}}",
            }),
            make_node("end_1", "end", {"outputs": [{"name": "text", "value": "{{#llm_1.text#}}"}]}),
        ],
        [make_edge("start_1", "llm_1"), make_edge("llm_1", "end_1")],
    )
    result, events = await run_graph(dsl, {"q": "hi"}, stream=True)
    assert result.status == "succeeded"
    assert result.outputs == {"text": "你好"}
    assert result.total_tokens == 4
    deltas = [e.payload["delta"] for e in events.by_type("node.delta")]
    assert deltas == ["你", "好"]
