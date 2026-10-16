"""可观测性升级测试矩阵：错误分类 / 异常注入 / 诊断日志落库 / 重试 / SSE 压力。

对应交付要求：
1. HTTP 节点 500/超时、LLM 报错、代码除零/语法错误、上游变量缺失 →
   引擎优雅捕获并在 wf_node_execution_logs 记录精确节点与堆栈（不崩服务）；
2. 节点重试计数；
3. 运行级失败定位（error_node_id / error_code）；
4. SSE 高频推送不丢事件；
5. 日志接口多租户隔离（404）。
"""
import json

import httpx
import pytest

from app.core.workflow_engine import WorkflowEventType, parse_graph
from app.core.workflow_engine.errors import ErrorCode, classify
from app.core.workflow_engine.executors import knowledge as knowledge_mod
from app.core.workflow_engine.variables import VariablePool, VariableResolutionError
from tests.workflow.conftest import EventCollector, make_dsl, make_edge, make_node, run_graph


# ============================================================
# 1. 错误分类单元测试
# ============================================================
def test_classify_variable_not_found():
    err = VariableResolutionError("变量引用不存在：{{#ghost.x#}}", ref="ghost.x")
    info = classify(err, "llm")
    assert info.code == ErrorCode.VARIABLE_NOT_FOUND
    assert info.detail["ref"] == "ghost.x"
    assert "聚合" in info.suggestion


def test_classify_http_timeout_and_upstream():
    info = classify(httpx.ConnectTimeout("read timeout"), "http_request")
    assert info.code == ErrorCode.HTTP_TIMEOUT
    info2 = classify(httpx.ConnectError("connection refused"), "http_request")
    assert info2.code == ErrorCode.HTTP_CONNECTION_ERROR
    info3 = classify(RuntimeError("HTTP 接口返回 502：bad gateway"), "http_request")
    assert info3.code == ErrorCode.HTTP_UPSTREAM_ERROR
    assert info3.detail["status"] == 502
    assert "ignore_errors" in info3.suggestion


def test_classify_llm_and_code_and_condition():
    info = classify(RuntimeError("LLM 接口返回 429：rate limited"), "llm")
    assert info.code == ErrorCode.LLM_API_ERROR and info.detail["status"] == 429

    syntax = SyntaxError("invalid syntax (line 1)")
    info2 = classify(syntax, "code")
    assert info2.code == ErrorCode.PYTHON_SYNTAX_ERROR

    info3 = classify(RuntimeError("ZeroDivisionError: division by zero"), "code")
    assert info3.code == ErrorCode.CODE_RUNTIME_ERROR

    info4 = classify(ValueError("不支持的条件运算符：'teleport'"), "if_else")
    assert info4.code == ErrorCode.CONDITION_EVAL_FAILED

    info5 = classify(ValueError("未命中任何变量"), "variable_aggregator")
    assert info5.code == ErrorCode.AGGREGATOR_NO_MATCH

    info6 = classify(ValueError("模板渲染失败"), "template")
    assert info6.code == ErrorCode.TEMPLATE_RENDER_ERROR


def test_classify_stack_trace_present():
    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        info = classify(exc, "code")
    assert "RuntimeError: boom" in info.stack_trace
    assert "traceback" in info.stack_trace.lower() or "Traceback" in info.stack_trace


def test_classify_code_runtime_error_without_message_is_readable():
    info = classify(RuntimeError(), "code")
    assert info.code == ErrorCode.CODE_RUNTIME_ERROR
    assert "RuntimeError" in info.message
    assert "没有提供错误描述" in info.message


# ============================================================
# 2. 引擎异常注入：优雅捕获 + 精确归因
# ============================================================
@pytest.fixture
def bypass_ssrf_guard(monkeypatch):
    """引擎级 HTTP 测试绕过私网守卫（mock.local 无 DNS，且不发起真实请求）。"""
    import app.core.workflow_engine.executors.http as http_mod

    async def _noop(_url: str) -> None:
        return None

    monkeypatch.setattr(http_mod, "_guard_private_host", _noop)


def _linear_with(node_type: str, data: dict, ref: str | None = None):
    return make_dsl(
        [
            make_node("start_1", "start"),
            make_node("bad_1", node_type, data),
            make_node("end_1", "end", {"outputs": [{"name": "v", "value": ref or "{{#bad_1.output#}}"}]}),
        ],
        [make_edge("start_1", "bad_1"), make_edge("bad_1", "end_1")],
    )


@pytest.mark.asyncio
async def test_code_syntax_error_classified_and_run_fails():
    dsl = _linear_with("code", {"language": "python3", "code": "def main(variables)\n    return {}\n"})
    result, events = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_node_id == "bad_1"
    assert result.error_code == ErrorCode.PYTHON_SYNTAX_ERROR
    failed = [e for e in events.by_type("node.completed") if e.payload["node_id"] == "bad_1"][0]
    assert failed.payload["error_code"] == ErrorCode.PYTHON_SYNTAX_ERROR
    assert failed.payload["stack_trace"]  # 有完整堆栈
    # 下游被跳过但同样落事件
    end_payload = [e for e in events.by_type("node.completed") if e.payload["node_id"] == "end_1"][0]
    assert end_payload.payload["status"] == "skipped"


@pytest.mark.asyncio
async def test_code_runtime_error_zero_division():
    dsl = _linear_with("code", {
        "language": "python3",
        "code": "def main(variables):\n    return {'x': 1 / 0}\n",
    })
    result, _ = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_code == ErrorCode.CODE_RUNTIME_ERROR
    assert "ZeroDivisionError" in result.error


@pytest.mark.asyncio
async def test_missing_upstream_variable_classified(monkeypatch):
    # HTTP 节点引用不存在的变量 → VARIABLE_NOT_FOUND（不可重试，立即失败）
    dsl = _linear_with("http_request", {
        "method": "GET", "url": "http://mock.local/{{#ghost.var#}}", "body_type": "none",
    })
    result, events = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_code == ErrorCode.VARIABLE_NOT_FOUND
    failed = [e for e in events.by_type("node.completed") if e.payload["node_id"] == "bad_1"][0]
    assert failed.payload["error_detail"]["ref"] == "ghost.var"
    # 失败节点带变量池快照（"因何种入参失败"）
    assert "inputs" in failed.payload


def _mock_http_client(monkeypatch, handler):
    from app.core.workflow_engine.executors import http as http_mod

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(http_mod.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_http_500_fails_node_and_classified(monkeypatch, bypass_ssrf_guard):
    _mock_http_client(monkeypatch, lambda request: httpx.Response(500, text="server exploded"))
    dsl = _linear_with("http_request", {"method": "GET", "url": "http://mock.local/api", "body_type": "none"})
    result, events = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_code == ErrorCode.HTTP_UPSTREAM_ERROR
    failed = [e for e in events.by_type("node.completed") if e.payload["node_id"] == "bad_1"][0]
    assert failed.payload["error_detail"]["status"] == 500


@pytest.mark.asyncio
async def test_http_500_ignore_errors_passes_response(monkeypatch, bypass_ssrf_guard):
    _mock_http_client(monkeypatch, lambda request: httpx.Response(500, text="boom"))
    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("h", "http_request", {"method": "GET", "url": "http://mock.local/api", "body_type": "none", "ignore_errors": True}),
            make_node("end_1", "end", {"outputs": [{"name": "code", "value": "{{#h.status_code#}}"}]}),
        ],
        [make_edge("start_1", "h"), make_edge("h", "end_1")],
    )
    result, _ = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.outputs == {"code": 500}


@pytest.mark.asyncio
async def test_http_timeout_classified(monkeypatch, bypass_ssrf_guard):
    def slow_handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    _mock_http_client(monkeypatch, slow_handler)
    dsl = _linear_with("http_request", {"method": "GET", "url": "http://mock.local/slow", "body_type": "none"})
    result, _ = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_code == ErrorCode.HTTP_TIMEOUT


@pytest.mark.asyncio
async def test_llm_error_classified(monkeypatch):
    import app.core.workflow_engine.executors.llm as llm_mod

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(503, text="overloaded"))

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)
    dsl = _linear_with("llm", {
        "provider": "custom", "model": "m", "api_base": "http://mock.local/v1",
        "api_key": "k", "prompt": "hi",
    })
    result, _ = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_code == ErrorCode.LLM_API_ERROR
    assert result.error_code == "LLM_API_ERROR"


@pytest.mark.asyncio
async def test_llm_empty_response_ok(monkeypatch):
    """LLM 返回空文本（finish ok 但无内容）→ 输出为空但不失败（交给下游判断）。

    引擎语义：空响应不是异常；如需拦截由下游 if_else 判空。这里验证不崩 + 输出可见。
    """
    import app.core.workflow_engine.executors.llm as llm_mod

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
        "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1},
    }))

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)
    dsl = _linear_with("llm", {
        "provider": "custom", "model": "m", "api_base": "http://mock.local/v1",
        "api_key": "k", "prompt": "hi",
    }, ref="{{#bad_1.text#}}")
    result, _ = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.outputs == {"v": ""}


# ============================================================
# 3. 节点重试机制
# ============================================================
@pytest.mark.asyncio
async def test_http_retry_succeeds_on_second_attempt(monkeypatch, bypass_ssrf_guard):
    calls = {"n": 0}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="transient")
        return httpx.Response(200, json={"ok": True})

    _mock_http_client(monkeypatch, flaky_handler)
    dsl = _linear_with("http_request", {
        "method": "GET", "url": "http://mock.local/api", "body_type": "none", "max_retries": 2,
    }, ref="{{#bad_1.status_code#}}")
    result, events = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.outputs == {"v": 200}
    assert calls["n"] == 2
    done = [e for e in events.by_type("node.completed") if e.payload["node_id"] == "bad_1"][0]
    assert done.payload["retry_count"] == 1
    logs = done.payload["step_logs"]
    assert any("重试" in l["message"] for l in logs)


@pytest.mark.asyncio
async def test_http_no_retry_by_default(monkeypatch, bypass_ssrf_guard):
    calls = {"n": 0}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, text="down")

    _mock_http_client(monkeypatch, flaky_handler)
    dsl = _linear_with("http_request", {"method": "GET", "url": "http://mock.local/api", "body_type": "none"})
    result, _ = await run_graph(dsl)
    assert result.status == "failed"
    assert calls["n"] == 1  # 默认不重试


@pytest.mark.asyncio
async def test_variable_error_never_retried(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={})

    _mock_http_client(monkeypatch, handler)
    dsl = _linear_with("http_request", {
        "method": "GET", "url": "http://mock.local/{{#ghost.var#}}", "body_type": "none", "max_retries": 3,
    })
    result, _ = await run_graph(dsl)
    assert result.error_code == ErrorCode.VARIABLE_NOT_FOUND
    assert calls["n"] == 0  # 变量解析在请求前失败，且不重试


# ============================================================
# 4. 知识库检索节点
# ============================================================
@pytest.mark.asyncio
async def test_knowledge_retrieval_success(monkeypatch):
    # 桩要跟着新签名走：_check_kb / _do_search 现在带的是**调用方身份**
    # （tenant_id 那层之外还加了 user_id —— 权限过滤要用调用方的钥匙包，
    #  不再只是"租户"，见 tests/workflow/test_knowledge_retrieval_permission.py）
    monkeypatch.setattr(
        knowledge_mod, "_check_kb",
        lambda kb_id, tenant_id=None, user_id=None: None)
    monkeypatch.setattr(knowledge_mod, "_do_search", lambda q, kb_id, top_k, user_id=None: [
        {"text": "退款政策：7 天无理由", "score": 0.91, "kb_id": kb_id, "filename": "policy.pdf"},
        {"text": "发货时效 48 小时", "score": 0.42, "kb_id": kb_id, "filename": "faq.pdf"},
    ])
    dsl = make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "q", "type": "string"}]}),
            make_node("kb_1", "knowledge_retrieval", {
                "kb_id": 7, "query": "{{#start_1.q#}}", "top_k": 2, "score_threshold": 0.5,
            }),
            make_node("end_1", "end", {"outputs": [
                {"name": "count", "value": "{{#kb_1.count#}}"},
                {"name": "first", "value": "{{#kb_1.results.0.filename#}}"},
            ]}),
        ],
        [make_edge("start_1", "kb_1"), make_edge("kb_1", "end_1")],
    )
    result, _ = await run_graph(dsl, {"q": "退款"})
    assert result.status == "succeeded"
    assert result.outputs == {"count": 1, "first": "policy.pdf"}  # 0.42 被阈值 0.5 过滤
    state = result.node_states["kb_1"]
    assert "退款政策" in state.outputs["context"]
    assert state.metadata["filtered_by_threshold"] == 1


@pytest.mark.asyncio
async def test_knowledge_retrieval_kb_not_found():
    # 本机 MySQL 无 kb_id=999999 的知识库 → 分类为 KNOWLEDGE_BASE_NOT_FOUND
    dsl = _linear_with("knowledge_retrieval", {"kb_id": 99999999, "query": "x"})
    result, _ = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_code == ErrorCode.KNOWLEDGE_BASE_NOT_FOUND


# ============================================================
# 5. SSE 高频推送压力：事件不丢、顺序不乱
# ============================================================
@pytest.mark.asyncio
async def test_sse_high_frequency_deltas_no_loss(monkeypatch):
    """LLM 流式 500 个增量块：全部按序到达事件流（前端渲染层依赖此保证）。"""
    import app.core.workflow_engine.executors.llm as llm_mod

    n = 500
    body_parts = []
    for i in range(n):
        body_parts.append("data: " + json.dumps({"choices": [{"delta": {"content": str(i)}}]}) + "\n\n")
    body_parts.append("data: " + json.dumps({
        "choices": [{"delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }) + "\n\n")
    body_parts.append("data: [DONE]\n\n")
    chunks = "".join(body_parts).encode()
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=chunks))

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)

    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("llm_1", "llm", {
                "provider": "custom", "model": "m", "api_base": "http://mock.local/v1",
                "api_key": "k", "prompt": "hi",
            }),
            make_node("end_1", "end", {"outputs": [{"name": "t", "value": "{{#llm_1.text#}}"}]}),
        ],
        [make_edge("start_1", "llm_1"), make_edge("llm_1", "end_1")],
    )
    collector = EventCollector()
    from app.core.workflow_engine import GraphEngine

    engine = GraphEngine(parse_graph(dsl), {}, on_event=collector, stream=True, run_id="stress")
    result = await engine.run()
    assert result.status == "succeeded"
    deltas = [e.payload["delta"] for e in collector.by_type("node.delta")]
    assert len(deltas) == n, f"丢失 {n - len(deltas)} 个增量事件"
    assert deltas == [str(i) for i in range(n)], "事件顺序被破坏"
    assert result.outputs["t"] == "".join(str(i) for i in range(n))


@pytest.mark.asyncio
async def test_node_log_events_streamed():
    """打点日志以 node.log 事件流式发出（前端实时日志控制台数据源）。"""
    dsl = _linear_with("code", {"language": "python3", "code": "def main(v):\n    return {}\n"})
    collector = EventCollector()
    from app.core.workflow_engine import GraphEngine

    engine = GraphEngine(parse_graph(dsl), {}, on_event=collector, run_id="logs")
    await engine.run()
    log_events = collector.by_type("node.log")
    started = [e for e in log_events if e.payload["node_id"] == "bad_1"]
    assert any("开始执行" in e.payload["message"] for e in started)


# ============================================================
# 6. API 层：诊断日志落库 + 多租户隔离（SQLite 集成）
# ============================================================
def test_run_persists_diagnostic_logs_and_run_error_fields(alice_env):
    from tests.workflow.conftest import login_as

    login_as(alice_env, 1)
    client = alice_env.client
    graph = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_1", "code", {"language": "python3", "code": "def main(v):\n    raise ValueError('注入的运行时错误')\n"}),
            make_node("end_1", "end"),
        ],
        [make_edge("start_1", "code_1"), make_edge("code_1", "end_1")],
    )
    wf = client.post("/workflows", json={"name": "诊断测试", "graph_dsl": graph}).json()
    run = client.post(f"/workflows/{wf['id']}/run", json={"inputs": {}, "source": "draft"}).json()
    assert run["status"] == "failed"
    assert run["error_node_id"] == "code_1"
    assert "CODE_RUNTIME_ERROR" in run["error_code"]

    logs = client.get(f"/workflows/{wf['id']}/runs/{run['id']}/logs").json()
    assert len(logs) == 3
    by_node = {l["node_id"]: l for l in logs}
    failed_log = by_node["code_1"]
    assert failed_log["error_type"] == "CODE_RUNTIME_ERROR"
    assert "注入的运行时错误" in failed_log["error_message"]
    assert failed_log["stack_trace"]
    assert failed_log["error_suggestion"]
    assert failed_log["node_name"] == "code_1"
    assert isinstance(failed_log["step_logs"], list) and failed_log["step_logs"]
    assert failed_log["execution_time_ms"] >= 0
    # 成功节点也有诊断行（含打点）
    ok_log = by_node["start_1"]
    assert ok_log["status"] == "succeeded" and ok_log["error_type"] is None
    # 紧凑状态表与诊断表都在
    detail = client.get(f"/workflows/{wf['id']}/runs/{run['id']}").json()
    assert len(detail["node_executions"]) == 3
    assert detail["error_node_id"] == "code_1"


def test_run_logs_tenant_isolation(alice_env):
    from tests.workflow.conftest import login_as

    login_as(alice_env, 1)
    graph = make_dsl(
        [make_node("start_1", "start"), make_node("end_1", "end")],
        [make_edge("start_1", "end_1")],
    )
    wf = alice_env.client.post("/workflows", json={"name": "日志隔离", "graph_dsl": graph}).json()
    run = alice_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {}, "source": "draft"}).json()

    # bob（另一租户）访问 → 404
    login_as(alice_env, 2)
    resp = alice_env.client.get(f"/workflows/{wf['id']}/runs/{run['id']}/logs")
    assert resp.status_code == 404
    # 运行详情同样 404
    assert alice_env.client.get(f"/workflows/{wf['id']}/runs/{run['id']}").status_code == 404


def test_workflow_persists_step_logs_for_success_run(alice_env):
    from tests.workflow.conftest import login_as

    login_as(alice_env, 1)
    client = alice_env.client
    graph = {
        "version": "1.0",
        "nodes": [
            {"id": "start_1", "type": "start", "title": "开始", "position": {"x": 0, "y": 0}, "data": {}},
            {"id": "code_1", "type": "code", "title": "处理", "position": {"x": 200, "y": 0},
             "data": {"language": "python3", "code": "def main(variables):\n    return {'ok': 1}\n"}},
            {"id": "end_1", "type": "end", "title": "结束", "position": {"x": 400, "y": 0},
             "data": {"outputs": [{"name": "r", "value": "{{#code_1.ok#}}"}]}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "code_1"},
            {"id": "e2", "source": "code_1", "target": "end_1"},
        ],
        "features": {},
    }
    wf = client.post("/workflows", json={"name": "成功日志", "graph_dsl": graph}).json()
    run = client.post(f"/workflows/{wf['id']}/run", json={"inputs": {}, "source": "draft"}).json()
    assert run["status"] == "succeeded"
    logs = client.get(f"/workflows/{wf['id']}/runs/{run['id']}/logs").json()
    code_log = next(l for l in logs if l["node_id"] == "code_1")
    messages = [s["message"] for s in (code_log["step_logs"] or [])]
    assert any("开始执行" in m for m in messages)
    assert code_log["outputs"] == {"ok": 1}
    # 事件时间戳单调
    ts_list = [s["ts"] for s in code_log["step_logs"]]
    assert ts_list == sorted(ts_list)
