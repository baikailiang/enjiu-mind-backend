"""
LangGraph 引擎 ↔ 自研 GraphEngine 的等价性测试。

同一份 DSL 分别用两个引擎各跑一遍，比对：
- RunResult.status / outputs / total_tokens / error
- 每个节点的 status（pending/running/succeeded/failed/skipped 归一化后）
- 事件类型计数（workflow.* 与 node.* 的出现次数）

覆盖：线性、并行汇合（AND 屏障）、if_else 真/假分支、节点失败中止、
continue_on_error、单节点超时、多 end 输出合并、断连节点跳过、必填输入缺失。
"""
import pytest

from app.core.workflow_engine import GraphEngine, parse_graph
from app.core.workflow_engine.langgraph_engine import LangGraphEngine
from tests.workflow.conftest import make_dsl, make_edge, make_node


def _code(expr: str) -> dict:
    return {
        "language": "python3",
        "code": f"def main(variables):\n    return {expr}\n",
    }


LINEAR = make_dsl(
    [
        make_node("start_1", "start", {"variables": [{"name": "q", "type": "string", "required": True}]}, x=0),
        make_node("code_1", "code", {
            "language": "python3",
            "code": "def main(variables):\n    return {'v': len(variables['q'])}\n",
            "variables": [{"name": "q", "value": "{{#start_1.q#}}"}],
        }, x=1),
        make_node("template_1", "template", {
            "template": "长度={{ n }}",
            "variables": [{"name": "n", "value": "{{#code_1.v#}}"}],
        }, x=2),
        make_node("end_1", "end", {"outputs": [{"name": "result", "value": "{{#template_1.output#}}"}]}, x=3),
    ],
    [make_edge("start_1", "code_1"), make_edge("code_1", "template_1"), make_edge("template_1", "end_1")],
)

PARALLEL = make_dsl(
    [
        make_node("start_1", "start"),
        make_node("code_a", "code", _code("{'v': 'A', 'n': None}")),
        make_node("code_b", "code", _code("{'v': 'B'}")),
        make_node("agg_1", "variable_aggregator", {"variables": ["{{#code_a.n#}}", "{{#code_a.v#}}", "{{#code_b.v#}}"]}),
        make_node("end_1", "end", {"outputs": [{"name": "chosen", "value": "{{#agg_1.output#}}"}]}),
    ],
    [make_edge("start_1", "code_a"), make_edge("start_1", "code_b"),
     make_edge("code_a", "agg_1"), make_edge("code_b", "agg_1"), make_edge("agg_1", "end_1")],
)

BRANCH = make_dsl(
    [
        make_node("start_1", "start", {"variables": [{"name": "num", "type": "number", "required": True}]}),
        make_node("branch_1", "if_else", {"cases": [
            {"id": "big", "logical": "and", "conditions": [{"left": "{{#start_1.num#}}", "operator": "gt", "right": 5}]},
        ]}),
        make_node("code_true", "code", _code("{'path': 'big'}")),
        make_node("code_false", "code", _code("{'path': 'small'}")),
        make_node("agg_1", "variable_aggregator", {"variables": ["{{#code_true.path#}}", "{{#code_false.path#}}"]}),
        make_node("end_1", "end", {"outputs": [{"name": "path", "value": "{{#agg_1.output#}}"}]}),
    ],
    [make_edge("start_1", "branch_1"), make_edge("branch_1", "code_true", handle="case-big"),
     make_edge("branch_1", "code_false", handle="else"),
     make_edge("code_true", "agg_1"), make_edge("code_false", "agg_1"), make_edge("agg_1", "end_1")],
)

FAILING = make_dsl(
    [
        make_node("start_1", "start"),
        make_node("code_bad", "code", {"language": "python3", "code": "def main(v):\n    raise RuntimeError('kaboom')\n", "continue_on_error": True}),
        make_node("template_1", "template", {"template": "ok", "variables": []}),
        make_node("end_1", "end", {"outputs": [{"name": "out", "value": "{{#template_1.output#}}"}]}),
    ],
    [make_edge("start_1", "code_bad"), make_edge("code_bad", "template_1"), make_edge("template_1", "end_1")],
)

FAILING_ABORT = make_dsl(
    [
        make_node("start_1", "start"),
        make_node("code_bad", "code", {"language": "python3", "code": "def main(v):\n    raise RuntimeError('kaboom')\n"}),
        make_node("template_1", "template", {"template": "ok", "variables": []}),
        make_node("end_1", "end", {"outputs": [{"name": "out", "value": "{{#template_1.output#}}"}]}),
    ],
    [make_edge("start_1", "code_bad"), make_edge("code_bad", "template_1"), make_edge("template_1", "end_1")],
)

TIMEOUT = make_dsl(
    [
        make_node("start_1", "start"),
        make_node("code_slow", "code", {"language": "python3", "code": "import time\ndef main(v):\n    time.sleep(5)\n    return {}\n", "timeout": 1}),
        make_node("end_1", "end"),
    ],
    [make_edge("start_1", "code_slow"), make_edge("code_slow", "end_1")],
)

MULTI_END = make_dsl(
    [
        make_node("start_1", "start"),
        make_node("code_1", "code", _code("{'v': 1}")),
        make_node("end_a", "end", {"outputs": [{"name": "a", "value": "{{#code_1.v#}}"}]}),
        make_node("end_b", "end", {"outputs": [{"name": "b", "value": 2}]}),
    ],
    [make_edge("start_1", "code_1"), make_edge("code_1", "end_a"), make_edge("code_1", "end_b")],
)

DISCONNECTED = make_dsl(
    [
        make_node("start_1", "start"),
        make_node("end_1", "end", {"outputs": []}),
        make_node("lonely", "code", {"code": "def main(v):\n    return {}\n"}),
    ],
    [make_edge("start_1", "end_1")],
)

MISSING_INPUT = LINEAR  # 复用线性图，但 inputs 为空 → start 必填缺失


class _Collector:
    def __init__(self):
        self.events = []

    def __call__(self, event):
        self.events.append(event.type)


async def _run(engine_cls, dsl, inputs, **kw):
    collector = _Collector()
    engine = engine_cls(parse_graph(dsl), inputs, run_id="parity", on_event=collector, **kw)
    result = await engine.run()
    counts = {}
    for t in collector.events:
        counts[t] = counts.get(t, 0) + 1
    return result, counts


def _norm(result):
    return {
        "status": result.status,
        "outputs": result.outputs,
        "tokens": result.total_tokens,
        "error": (result.error or "").split("[")[0][:40],
        "nodes": {nid: s.status for nid, s in sorted(result.node_states.items())},
    }


CASES = [
    ("linear", LINEAR, {"q": "退款请求"}, {}),
    ("parallel_converge", PARALLEL, {}, {}),
    ("branch_true", BRANCH, {"num": 10}, {}),
    ("branch_false", BRANCH, {"num": 1}, {}),
    ("continue_on_error", FAILING, {}, {}),
    ("failure_aborts", FAILING_ABORT, {}, {}),
    ("timeout", TIMEOUT, {}, {}),
    ("multi_end", MULTI_END, {}, {}),
    ("disconnected_skip", DISCONNECTED, {}, {}),
    ("missing_required", MISSING_INPUT, {}, {}),
]


@pytest.mark.parametrize("name,dsl,inputs,kw", CASES)
@pytest.mark.asyncio
async def test_parity(name, dsl, inputs, kw):
    rn, en = await _run(GraphEngine, dsl, inputs, **kw)
    rl, el = await _run(LangGraphEngine, dsl, inputs, **kw)
    assert _norm(rn) == _norm(rl), f"[{name}]\n  native={_norm(rn)}\n  langgr={_norm(rl)}"
    # 事件类型计数也要一致（node.* / workflow.* 出现次数）
    assert en == el, f"[{name}] 事件计数不一致:\n  native={en}\n  langgr={el}"


@pytest.mark.asyncio
async def test_linear_started_order_matches():
    """线性图：node.started 的顺序必须与自研引擎一致。"""
    started = []
    native = GraphEngine(parse_graph(LINEAR), {"q": "x"}, run_id="p", on_event=lambda e: started.append(e) if e.type == "node.started" else None)
    await native.run()
    native_order = [e.payload["node_id"] for e in started]

    started.clear()
    lg = LangGraphEngine(parse_graph(LINEAR), {"q": "x"}, run_id="p", on_event=lambda e: started.append(e) if e.type == "node.started" else None)
    await lg.run()
    lg_order = [e.payload["node_id"] for e in started]
    assert lg_order == native_order == ["start_1", "code_1", "template_1", "end_1"]


@pytest.mark.asyncio
async def test_llm_streaming_delta_parity(monkeypatch):
    """整图流式：LLM 节点的 node.delta 事件与最终输出要和自研引擎一致。"""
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

    async def run(engine_cls):
        deltas, result = [], None

        def on_event(e):
            if e.type == "node.delta":
                deltas.append(e.payload["delta"])

        result = await engine_cls(parse_graph(dsl), {"q": "hi"}, run_id="p", on_event=on_event, stream=True).run()
        return result, deltas

    rn, dn = await run(GraphEngine)
    rl, dl = await run(LangGraphEngine)
    assert rl.outputs == rn.outputs == {"text": "你好"}
    assert rl.total_tokens == rn.total_tokens == 4
    assert dl == dn == ["你", "好"]


@pytest.mark.asyncio
async def test_parallel_branch_edges_into_same_target():
    """回归：同一来源的多条分支边汇入同一节点（如两条 case 线接同一个下游）。

    旧实现的 gate 计数按边数（2），而 tick 广播按目标去重（只发 1 个）——
    gate 永远等不齐，汇合节点既不执行也不跳过，运行「成功」但结果为空。
    """
    dsl = make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "q", "type": "string"}]}),
            make_node("branch_1", "if_else", {"cases": [
                {"id": "big", "title": "长文本", "conditions": [
                    {"left": "{{#start_1.q#}}", "operator": "gt", "right": "2"}]},
                {"id": "huge", "title": "超长文本", "conditions": [
                    {"left": "{{#start_1.q#}}", "operator": "gt", "right": "8"}]},
            ]}),
            # 两个 case 都指向同一个下游（共享汇合点），else 指向另一个
            make_node("shared_1", "template", {"template": "共享分支", "variables": []}),
            make_node("other_1", "template", {"template": "else分支", "variables": []}),
            make_node("end_1", "end", {"outputs": [{"name": "r", "value": "{{#shared_1.output#}}"}]}),
        ],
        [
            make_edge("start_1", "branch_1"),
            make_edge("branch_1", "shared_1", handle="case-big"),
            make_edge("branch_1", "shared_1", handle="case-huge"),
            make_edge("branch_1", "other_1", handle="else"),
            make_edge("shared_1", "end_1"),
            make_edge("other_1", "end_1"),
        ],
    )

    async def run(engine_cls):
        return await engine_cls(parse_graph(dsl), {"q": "hello"}).run()

    # 两个引擎行为一致：命中 big → shared 执行一次、other 跳过、end 有输出
    for engine in (GraphEngine, LangGraphEngine):
        result = await run(engine)
        assert result.status == "succeeded", f"{engine.__name__}: {result.error_code}"
        assert result.outputs == {"r": "共享分支"}, f"{engine.__name__}: {result.outputs}"
        # 内部状态机用 completed（对外事件才映射成 succeeded）
        assert result.node_states["shared_1"].status == "completed"
        assert result.node_states["other_1"].status == "skipped"
