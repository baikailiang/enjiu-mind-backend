"""《工作流功能测试报告》综合审查发现 #10–#19 的回归测试。

报告里 #1–#9 已在前一轮修完（见 test_contract_and_hardening.py），
本文件锁住的是剩下那批「待修」项，每条都对应一个具体故障或安全风险：

#10 运行记录脱敏：wf_node_executions / wf_node_execution_logs 存的是
    变量解析**之后**的值，对同租户所有成员可读，凭据会明文落库；
#11 DoS：图规模 / 迭代嵌套层数 / 并发运行数此前没有任何上限；
#12 前端保存竞态（在前端 __tests__ 里覆盖，本文件不涉及）；
#13 迭代节点超时是死代码：子引擎吞掉 CancelledError 并正常返回，
    导致 asyncio.wait_for 把「超时」当成「成功」返回；
#14 请求级 DB 会话被整段运行（含 SSE 流）占着，连接池会耗尽；
#15 运行中可重复触发重跑（前端覆盖）；
#16 前端 validateGraph 不校验分支端点（前端覆盖）；
#17 文档解析的 NamedTemporaryFile(delete=False) 从不删除；
#18 executors.__all__ 漏了 8 个已注册的执行器；
#19 GraphSpec.outgoing/incoming 在热路径上 O(E) 线性扫描。
"""
import asyncio
import os
import sys
import time
import types
from typing import Any

import httpx
import pytest

from tests.workflow.conftest import LINEAR_GRAPH, login_as

MINIMAL_SUBGRAPH = {
    "version": "1.0",
    "nodes": [
        {"id": "start_1", "type": "start", "title": "开始", "position": {"x": 0, "y": 0},
         "data": {"variables": [{"name": "item", "type": "string"}]}},
        {"id": "end_1", "type": "end", "title": "结束", "position": {"x": 200, "y": 0},
         "data": {"outputs": [{"name": "item", "value": "{{#start_1.item#}}"}]}},
    ],
    "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
    "features": {},
}


# ============================================================
# #10 运行记录脱敏
# ============================================================
def test_redact_mapping_masks_credential_headers_only():
    from app.core.workflow_engine.redaction import MASK, redact_mapping

    out = redact_mapping({
        "Authorization": "Bearer sk-real-secret",
        "X-API-Key": "abc123",
        "Cookie": "sid=deadbeef",
        "Content-Type": "application/json",
        "X-Trace-Id": "t-1",
    })
    assert out["Authorization"] == MASK
    assert out["X-API-Key"] == MASK
    assert out["Cookie"] == MASK
    # 非敏感的请求头必须原样保留 —— 脱敏不能把排错信息一起吃掉
    assert out["Content-Type"] == "application/json"
    assert out["X-Trace-Id"] == "t-1"


def test_redact_mapping_handles_empty_and_none_values():
    from app.core.workflow_engine.redaction import redact_mapping

    assert redact_mapping(None) == {}
    assert redact_mapping({}) == {}
    # 值统一成字符串：这一列要能直接 JSON 序列化进 JSON 列
    assert redact_mapping({"page": 2}) == {"page": "2"}


def test_redact_url_masks_sensitive_query_values():
    from app.core.workflow_engine.redaction import redact_url

    out = redact_url("https://api.example.com/v1/chat?apikey=SECRET123&page=2&q=hello")
    assert "SECRET123" not in out, "查询串里的令牌必须掩码（工具节点支持 ?apikey= 传令牌）"
    assert "page=2" in out and "q=hello" in out, "非敏感参数必须保留"
    # 没有查询串时原样返回，不做多余改写
    plain = "https://api.example.com/v1/chat"
    assert redact_url(plain) == plain
    assert redact_url("") == ""


def test_redact_secrets_covers_bearer_kv_and_sk_forms():
    from app.core.workflow_engine.redaction import redact_secrets

    text = (
        "Authorization: Bearer eyJhbGciOi.abc.def\n"
        "api_key=SECRET123\n"
        "X-Token: 'abcdef123456'\n"
        "key=sk-abcdefgh12345678\n"
    )
    out = redact_secrets(text)
    for secret in ("eyJhbGciOi.abc.def", "SECRET123", "abcdef123456", "sk-abcdefgh12345678"):
        assert secret not in out, f"凭据 {secret!r} 没被掩码：{out!r}"
    # 正常文本不受影响
    assert redact_secrets("连接超时：https://api.example.com/v1/x") == "连接超时：https://api.example.com/v1/x"
    assert redact_secrets("") == ""


def test_redact_stack_masks_and_truncates():
    from app.core.workflow_engine.redaction import MAX_STACK_TRACE_CHARS, redact_stack

    short = "Traceback:\n  api_key=SECRET123\n"
    assert "SECRET123" not in redact_stack(short)

    long_stack = "Traceback\n" + ("x" * (MAX_STACK_TRACE_CHARS + 500))
    out = redact_stack(long_stack)
    assert out.endswith("...[堆栈过长已截断]")
    assert len(out) < MAX_STACK_TRACE_CHARS + 100


def test_redact_obj_recurses_but_keeps_descriptive_fields():
    """通用结构（inputs / error_detail）的键名匹配必须精确。

    `auth_type` 这类字段描述的是「凭据种类」，值本身不是凭据；
    宽松的 "auth" 子串匹配会把它整值掩掉，诊断信息反而变少。
    """
    from app.core.workflow_engine.redaction import MASK, redact_obj

    out = redact_obj({
        "headers": {"Authorization": "Bearer sk-abcdefgh12345678"},
        "auth_type": "api_key_query",
        "token": "abc123",
        "list": [{"secret": "s"}, "api_key=ABC123456"],
    })
    assert out["headers"]["Authorization"] == MASK
    assert out["token"] == MASK
    assert out["list"][0]["secret"] == MASK
    assert "ABC123456" not in out["list"][1]
    assert out["auth_type"] == "api_key_query", "描述性字段不能被误伤"


@pytest.mark.asyncio
async def test_http_node_metadata_does_not_leak_credentials(no_private_guard, monkeypatch):
    """HTTP 节点的 inputs 快照（会落库给同租户所有成员看）里不能有明文令牌。"""
    from app.core.workflow_engine.executors import HttpExecutor
    from app.core.workflow_engine.executors import http as http_mod
    from app.core.workflow_engine.redaction import MASK
    from app.core.workflow_engine.variables import VariablePool
    from tests.workflow.test_executors import build_ctx, build_node

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(http_mod.httpx, "AsyncClient", factory)

    node = build_node("h", "http_request", {
        "method": "GET",
        "url": "http://mock.local/api?apikey={{#start_1.ak#}}",
        "headers": {"Authorization": "Bearer {{#start_1.tk#}}", "X-Trace": "keep-me"},
        "params": {"token": "{{#start_1.tk#}}", "page": 2},
        "body_type": "none",
    })
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"tk": "LEAKED-TOKEN", "ak": "LEAKED-APIKEY"})

    result = await HttpExecutor().execute(build_ctx(node, pool))

    assert result.outputs["status_code"] == 200
    meta = result.metadata
    assert meta["inputs"]["headers"]["Authorization"] == MASK
    assert meta["inputs"]["headers"]["X-Trace"] == "keep-me"
    assert meta["inputs"]["params"]["token"] == MASK
    assert meta["inputs"]["params"]["page"] == "2"
    assert "LEAKED-APIKEY" not in str(meta), f"URL 上的令牌泄漏：{meta!r}"
    assert "LEAKED-TOKEN" not in str(meta), f"请求头里的令牌泄漏：{meta!r}"
    # outputs 是下游真正消费的数据，不能动
    assert result.outputs["json"]["ok"] is True


def test_runner_persists_redacted_inputs_and_trace(api_env):
    """落库边界统一脱敏：`inputs` / `stack_trace` / `error_message` / `error_detail`。

    这张表（wf_node_execution_logs）对同租户任意成员开放，是审计 #10 的核心。
    """
    from app.core.workflow_engine import runner as wf_runner
    from app.core.workflow_engine.events import WorkflowEvent, WorkflowEventType
    from app.models.workflow import WfNodeExecution, WfNodeExecutionLog

    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "脱敏落库", "graph_dsl": LINEAR_GRAPH}).json()
    run_id = api_env.client.post(
        f"/workflows/{wf['id']}/run", json={"inputs": {"q": "x"}, "source": "draft"}
    ).json()["id"]

    event = WorkflowEvent(
        type=WorkflowEventType.NODE_COMPLETED,
        payload={
            "run_id": run_id,
            "tenant_id": 1,
            "node_id": "http_1",
            "node_type": "http_request",
            "title": "调用外部接口",
            "sequence": 1,
            "status": "failed",
            "inputs": {
                "headers": {"Authorization": "Bearer LEAKED-BEARER-TOKEN"},
                "url": "https://api.example.com/x?apikey=LEAKED-QS-KEY",
                "auth_type": "api_key_query",
            },
            "outputs": {"body": "ok"},
            "error": "请求失败：api_key=LEAKED-ERR-KEY",
            "stack_trace": "Traceback:\n  key=sk-LEAKEDSTACKKEY1234\n",
            "error_detail": {"url": "https://api.example.com/x?token=LEAKED-DETAIL"},
            "execution_metadata": {
                "inputs": {"headers": {"X-API-Key": "LEAKED-META-KEY"}},
                "auth_type": "api_key_query",
            },
        },
    )
    wf_runner._db_upsert_node_event(event)

    with api_env.session_factory() as db:
        row = (
            db.query(WfNodeExecution)
            .filter(WfNodeExecution.run_id == run_id, WfNodeExecution.node_id == "http_1")
            .one()
        )
        log_row = (
            db.query(WfNodeExecutionLog)
            .filter(WfNodeExecutionLog.run_id == run_id, WfNodeExecutionLog.node_id == "http_1")
            .one()
        )

        for leak in ("LEAKED-BEARER-TOKEN", "LEAKED-QS-KEY", "LEAKED-META-KEY"):
            assert leak not in str(row.inputs), f"紧凑状态表 inputs 泄漏：{row.inputs!r}"
            assert leak not in str(log_row.inputs), f"诊断明细表 inputs 泄漏：{log_row.inputs!r}"
        assert "LEAKED-ERR-KEY" not in str(log_row.error_message)
        assert "LEAKEDSTACKKEY1234" not in str(log_row.stack_trace)
        assert "LEAKED-DETAIL" not in str(log_row.error_detail)

        # 描述性字段与 outputs 不受影响
        assert row.inputs["auth_type"] == "api_key_query"
        assert log_row.stack_trace.startswith("Traceback:")
        assert log_row.outputs == {"body": "ok"}


# ============================================================
# #11 DoS：图规模 / 嵌套层数 / 并发运行数
# ============================================================
def test_parse_graph_rejects_too_many_nodes():
    from app.core.workflow_engine.dsl import MAX_GRAPH_NODES, WorkflowDSLError, parse_graph
    from tests.workflow.conftest import make_dsl, make_node

    nodes = [make_node("start_1", "start")]
    nodes += [make_node(f"code_{i}", "code") for i in range(MAX_GRAPH_NODES)]
    with pytest.raises(WorkflowDSLError, match="节点数"):
        parse_graph(make_dsl(nodes, []))


def test_parse_graph_rejects_too_many_edges():
    from app.core.workflow_engine.dsl import MAX_GRAPH_EDGES, WorkflowDSLError, parse_graph
    from tests.workflow.conftest import make_dsl, make_edge, make_node

    nodes = [make_node("start_1", "start"), make_node("end_1", "end")]
    edges = [make_edge("start_1", "end_1", edge_id=f"e{i}") for i in range(MAX_GRAPH_EDGES + 1)]
    with pytest.raises(WorkflowDSLError, match="连线数"):
        parse_graph(make_dsl(nodes, edges))


def test_parse_graph_allows_graph_at_the_limit():
    """边界值本身必须放行：上限是 300 而不是 299。"""
    from app.core.workflow_engine.dsl import MAX_GRAPH_NODES, parse_graph
    from tests.workflow.conftest import make_dsl, make_node, python_code

    nodes = [make_node("start_1", "start")]
    nodes += [
        make_node(f"code_{i}", "code", python_code("return {'v': 1}"))
        for i in range(MAX_GRAPH_NODES - 1)
    ]
    graph = parse_graph(make_dsl(nodes, []))
    assert len(graph.nodes) == MAX_GRAPH_NODES


def _nested_iteration_dsl(depth: int) -> dict[str, Any]:
    """构造 depth 层迭代嵌套（每层子图里再放一个迭代节点）。"""
    inner: dict[str, Any] = MINIMAL_SUBGRAPH
    for i in range(depth):
        inner = {
            "version": "1.0",
            "nodes": [
                {"id": f"start_{i}", "type": "start", "title": "开始", "position": {"x": 0, "y": 0},
                 "data": {"variables": [{"name": "item", "type": "string"}]}},
                {"id": f"iter_{i}", "type": "iteration", "title": f"迭代{i}",
                 "position": {"x": 200, "y": 0},
                 "data": {"items": ["a", "b"], "subgraph": inner, "concurrency": 1,
                          "timeout": 30, "error_policy": "terminate"}},
                {"id": f"end_{i}", "type": "end", "title": "结束", "position": {"x": 400, "y": 0},
                 "data": {"outputs": [{"name": "item", "value": "{{#iter_%d.results#}}" % i}]}},
            ],
            "edges": [
                {"id": f"e{i}a", "source": f"start_{i}", "target": f"iter_{i}"},
                {"id": f"e{i}b", "source": f"iter_{i}", "target": f"end_{i}"},
            ],
            "features": {},
        }
    return inner


def test_iteration_nesting_depth_is_limited():
    """嵌套上限：允许 MAX_ITERATION_DEPTH 层，再多一层就拒绝。

    没有这个限制时，一份自引用的迭代 DSL 能让解析器/调度器无限递归下去。
    """
    from app.core.workflow_engine.dsl import MAX_ITERATION_DEPTH, WorkflowDSLError, parse_graph

    parse_graph(_nested_iteration_dsl(MAX_ITERATION_DEPTH))  # 上限内：不抛

    with pytest.raises(WorkflowDSLError, match="嵌套"):
        parse_graph(_nested_iteration_dsl(MAX_ITERATION_DEPTH + 1))


def test_run_endpoint_returns_429_when_concurrency_limit_reached(alice_env, monkeypatch):
    """并发运行数达上限时给 429（不是 500，也不是默默排队）。"""
    from app.core.config import settings
    from app.core.workflow_engine import runner as wf_runner

    login_as(alice_env, 1)
    wf = alice_env.client.post("/workflows", json={"name": "并发上限", "graph_dsl": LINEAR_GRAPH}).json()

    monkeypatch.setattr(settings, "WORKFLOW_MAX_CONCURRENT_RUNS", 1)
    # 占住唯一名额（用 setitem 保证测试结束后还原）
    monkeypatch.setitem(wf_runner._ACTIVE_RUNS, 987654321, object())

    resp = alice_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {"q": "x"}, "source": "draft"})
    assert resp.status_code == 429, resp.text
    assert "上限" in resp.json()["detail"]

    stream = alice_env.client.post(
        f"/workflows/{wf['id']}/run/stream", json={"inputs": {"q": "x"}, "source": "draft"}
    )
    assert stream.status_code == 429, "流式入口也必须拦下来"


def test_concurrency_limit_can_be_disabled(alice_env, monkeypatch):
    """0 表示不限制：小规模自建部署可以关掉这个闸门（配置为 0 时不再拦）。"""
    from app.core.config import settings
    from app.core.workflow_engine import runner as wf_runner

    login_as(alice_env, 1)
    wf = alice_env.client.post("/workflows", json={"name": "不限并发", "graph_dsl": LINEAR_GRAPH}).json()

    monkeypatch.setattr(settings, "WORKFLOW_MAX_CONCURRENT_RUNS", 0)
    order: list[str] = []

    async def spy_start(**kwargs: Any):
        order.append("start")
        raise wf_runner.WorkflowRunLimitError("假装到上限")  # 仍然短路，避免真的跑图

    monkeypatch.setattr(wf_runner, "start_run", spy_start)
    monkeypatch.setitem(wf_runner._ACTIVE_RUNS, 987654322, object())

    resp = alice_env.client.post(
        f"/workflows/{wf['id']}/run", json={"inputs": {"q": "x"}, "source": "draft"}
    )
    # 注册表非空也不再 429（0 = 关闭限制），而 start_run 里的 429 只用于证明我们确实走到了它
    assert order == ["start"]
    assert resp.status_code == 429
    assert "假装到上限" in resp.json()["detail"]


# ---------- #11 续：请求体上限 ----------
def test_sliding_window_limiter_blocks_beyond_quota():
    """窗口内第 limit+1 次被拒，并给出可用的 retry_after。"""
    from app.core.request_limits import SlidingWindowLimiter

    limiter = SlidingWindowLimiter(limit=2, window_seconds=60)
    assert limiter.hit("k")[0] is True
    assert limiter.hit("k")[0] is True
    allowed, retry_after = limiter.hit("k")
    assert allowed is False
    assert 0 < retry_after <= 60
    # 不同 key 各自计数，互不影响
    assert limiter.hit("other")[0] is True


def test_sliding_window_limiter_expires_and_can_be_disabled():
    from app.core.request_limits import SlidingWindowLimiter

    limiter = SlidingWindowLimiter(limit=1, window_seconds=0.05)
    assert limiter.hit("k")[0] is True
    assert limiter.hit("k")[0] is False
    time.sleep(0.06)
    assert limiter.hit("k")[0] is True, "窗口过去后必须重新放行"

    limiter.limit = 0
    for _ in range(50):
        assert limiter.hit("k")[0] is True, "0 = 不限制"


def test_run_endpoint_returns_429_over_rate_limit(alice_env, monkeypatch):
    """频率上限：超过配额后运行端点返回 429 并带 Retry-After。"""
    from app.core import request_limits
    from app.core.config import settings

    login_as(alice_env, 1)
    wf = alice_env.client.post("/workflows", json={"name": "限流", "graph_dsl": LINEAR_GRAPH}).json()

    monkeypatch.setattr(settings, "WORKFLOW_RUN_RATE_LIMIT_PER_MINUTE", 2)
    request_limits.get_run_limiter().reset()
    try:
        responses = [
            alice_env.client.post(
                f"/workflows/{wf['id']}/run", json={"inputs": {"q": "x"}, "source": "draft"}
            )
            for _ in range(3)
        ]
        assert [r.status_code for r in responses[:2]] == [200, 200]
        assert responses[2].status_code == 429
        assert "Retry-After" in responses[2].headers
        assert "频繁" in responses[2].json()["detail"]
    finally:
        request_limits.get_run_limiter().reset()


def test_rate_limit_is_process_wide_and_can_be_disabled(alice_env, monkeypatch):
    """0 = 关闭频率限制（默认部署不要误伤正常调试）。"""
    from app.core import request_limits
    from app.core.config import settings

    login_as(alice_env, 1)
    monkeypatch.setattr(settings, "WORKFLOW_RUN_RATE_LIMIT_PER_MINUTE", 0)
    request_limits.get_run_limiter().reset()
    for _ in range(5):
        request_limits.enforce_rate_limit("wf:run:1:1")  # 不抛即通过


def test_body_size_limit_dependency_rejects_oversized_content_length(monkeypatch):
    from fastapi import HTTPException, Request
    from app.core import request_limits
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_MAX_REQUEST_BODY_BYTES", 1024)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/workflows/1/run",
        "headers": [(b"content-length", b"2048")],
    }
    with pytest.raises(HTTPException) as excinfo:
        request_limits.enforce_body_size_limit(Request(scope))
    assert excinfo.value.status_code == 413
    assert "请求体过大" in excinfo.value.detail

    # 未超限 / 无 Content-Length（chunked）都不拦 —— 交给中间件按实际字节兜底
    ok = dict(scope, headers=[(b"content-length", b"512")])
    request_limits.enforce_body_size_limit(Request(ok))
    request_limits.enforce_body_size_limit(Request(dict(scope, headers=[])))


def test_body_size_middleware_caps_actual_bytes(monkeypatch):
    """中间件按**实际**收到的字节数判定 —— Content-Length 缺失或撒谎都拦得住。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core import request_limits
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_MAX_REQUEST_BODY_BYTES", 1024)

    app = FastAPI()
    app.add_middleware(request_limits.BodySizeLimitMiddleware)

    @app.post("/api/v1/workflows/1/run")
    async def _run() -> dict:
        return {"ok": True}

    @app.post("/other/upload")
    async def _upload() -> dict:
        return {"ok": True}

    client = TestClient(app)

    assert client.post("/api/v1/workflows/1/run", content=b"x" * 512).status_code == 200

    # 声明值超标：直接 413
    declared = client.post(
        "/api/v1/workflows/1/run", content=b"x" * 512,
        headers={"content-length": "2048"},
    )
    assert declared.status_code == 413
    assert "请求体过大" in declared.json()["detail"]

    # 声明值撒谎 + chunked（无 Content-Length）：按实际字节拦
    lying = client.post(
        "/api/v1/workflows/1/run",
        content=iter([b"y" * 4096]),
        headers={"transfer-encoding": "chunked"},
    )
    assert lying.status_code == 413

    # 前缀之外（知识库上传）不受影响
    assert client.post("/other/upload", content=b"x" * 4096).status_code == 200


def test_body_size_middleware_is_registered_on_the_app():
    """真实应用必须装上这个中间件，且落在 CORS 内侧（413 要带 CORS 头）。"""
    from app.core.request_limits import BodySizeLimitMiddleware
    from app.main import app

    names = [m.cls.__name__ for m in app.user_middleware]
    assert BodySizeLimitMiddleware.__name__ in names
    assert names.index(BodySizeLimitMiddleware.__name__) > names.index("CORSMiddleware")



# ============================================================
# #13 迭代超时：子引擎吞掉取消后不能再被当成「成功」
# ============================================================
class _StoppedResult:
    status = "stopped"
    outputs: dict[str, Any] = {}
    error = None
    error_node_id = None
    error_code = None


class _SwallowingEngine:
    """模仿 GraphEngine.run()：**吞掉 CancelledError 并正常返回**。

    这正是审计 #13 的根因：`asyncio.wait_for` 到点后 cancel 内部任务，
    若该任务吞掉取消并正常返回，wait_for 会把它的返回值当成结果交出来 ——
    于是 `except asyncio.TimeoutError` 永不触发，超时项被当成「成功」计入。
    """

    created: list["_SwallowingEngine"] = []

    def __init__(self, graph: Any, inputs: dict[str, Any], **kwargs: Any) -> None:
        self.inputs = inputs
        self.stopped = False
        _SwallowingEngine.created.append(self)

    async def run(self):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            return _StoppedResult()
        return _StoppedResult()

    def stop(self) -> None:
        self.stopped = True


class _FastEngine:
    """正常很快跑完的子引擎，用来证明改动没有误伤正常路径。"""

    def __init__(self, graph: Any, inputs: dict[str, Any], **kwargs: Any) -> None:
        self.inputs = inputs

    async def run(self):
        class _R:
            status = "succeeded"
            outputs = {"item": self.inputs["item"]}
            error = None
            error_node_id = None
            error_code = None

        return _R()

    def stop(self) -> None:
        pass


def _iteration_node(policy: str, timeout: float = 1.0):
    from tests.workflow.test_executors import build_node

    return build_node("iter", "iteration", {
        "items": ["a"],
        "subgraph": MINIMAL_SUBGRAPH,
        "concurrency": 1,
        "timeout": timeout,
        "error_policy": policy,
    })


@pytest.mark.asyncio
async def test_iteration_timeout_is_not_swallowed_as_success():
    """terminate 策略：超时必须抛 ITERATION_TIMEOUT，而不是拿回一个 stopped 结果。"""
    from app.core.workflow_engine.errors import ClassifiedError, ErrorCode, classify
    from app.core.workflow_engine.executors import IterationExecutor
    from tests.workflow.test_executors import build_ctx

    _SwallowingEngine.created = []
    ctx = build_ctx(_iteration_node("terminate"))
    ctx.engine_factory = _SwallowingEngine

    with pytest.raises(ClassifiedError) as excinfo:
        await IterationExecutor().execute(ctx)

    assert classify(excinfo.value, "iteration").code == ErrorCode.ITERATION_TIMEOUT
    # 超时的子引擎必须已经被停止，且不留后台幽灵任务
    assert all(e.stopped for e in _SwallowingEngine.created)


@pytest.mark.asyncio
async def test_iteration_timeout_skip_policy_records_error():
    """skip 策略：超时项记为 __error__ 并计入 error_count（原先 error_count 恒为 0）。"""
    from app.core.workflow_engine.executors import IterationExecutor
    from tests.workflow.test_executors import build_ctx

    _SwallowingEngine.created = []
    ctx = build_ctx(_iteration_node("skip"))
    ctx.engine_factory = _SwallowingEngine

    result = await IterationExecutor().execute(ctx)

    assert result.outputs["count"] == 1
    assert result.outputs["error_count"] == 1, "超时项必须计入 error_count"
    assert "超时" in str(result.outputs["results"][0])


@pytest.mark.asyncio
async def test_iteration_within_timeout_still_returns_outputs():
    """正常路径不受影响：按时跑完的子图照常返回 outputs。"""
    from app.core.workflow_engine.executors import IterationExecutor
    from tests.workflow.test_executors import build_ctx

    ctx = build_ctx(_iteration_node("terminate"))
    ctx.engine_factory = _FastEngine

    result = await IterationExecutor().execute(ctx)

    assert result.outputs["count"] == 1
    assert result.outputs["error_count"] == 0
    assert result.outputs["results"][0]["item"] == "a"


# ============================================================
# #14 请求级 DB 会话必须在整段 await 之前释放
# ============================================================
def test_release_request_session_closes_and_swallows_errors():
    from app.api.v1.endpoints.workflows import _release_request_session

    class _Session:
        closed = False

        def close(self) -> None:
            self.closed = True

    s = _Session()
    _release_request_session(s)
    assert s.closed

    class _Boom:
        def close(self) -> None:
            raise RuntimeError("连接已坏")

    # 释放失败不能影响正在创建运行的请求
    _release_request_session(_Boom())


def test_run_endpoint_releases_session_before_starting_run(alice_env, monkeypatch):
    """顺序断言：先释放请求级会话，再 await 启动运行。

    反过来的话，一条 SSE 流会攥着一个连接池连接直到流结束 ——
    几十路并发就把池子占满，整个服务对工作流接口失去响应（审计 #14）。
    """
    import app.api.v1.endpoints.workflows as wf_api
    from app.core.workflow_engine import runner as wf_runner

    login_as(alice_env, 1)
    wf = alice_env.client.post("/workflows", json={"name": "会话释放", "graph_dsl": LINEAR_GRAPH}).json()

    order: list[str] = []
    monkeypatch.setattr(wf_api, "_release_request_session", lambda db: order.append("release"))

    async def spy_start(**kwargs: Any):
        order.append("start")
        # 用并发上限异常短路：既能验证 429 映射，又不会真的把图跑起来
        raise wf_runner.WorkflowRunLimitError("同时进行的运行数已达上限（1），请等现有运行结束后再试")

    monkeypatch.setattr(wf_runner, "start_run", spy_start)

    resp = alice_env.client.post(
        f"/workflows/{wf['id']}/run", json={"inputs": {"q": "x"}, "source": "draft"}
    )

    assert order == ["release", "start"], f"释放与启动的顺序不对：{order}"
    assert resp.status_code == 429
    assert "上限" in resp.json()["detail"]


# ============================================================
# #17 文档解析：临时文件必须删除
# ============================================================
def _fake_docling(monkeypatch, converter_cls: type) -> None:
    """把 docling 换成假模块，避免测试真的去解析 PDF。"""
    fake_pkg = types.ModuleType("docling")
    fake_mod = types.ModuleType("docling.document_converter")
    fake_mod.DocumentConverter = converter_cls  # type: ignore[attr-defined]
    fake_pkg.document_converter = fake_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "docling", fake_pkg)
    monkeypatch.setitem(sys.modules, "docling.document_converter", fake_mod)


def test_document_extract_removes_temp_file_on_success(monkeypatch):
    from app.core.workflow_engine.executors.document import _do_extract

    seen: dict[str, str] = {}

    class _FakeDoc:
        def export_to_markdown(self) -> str:
            return "# 解析结果"

    class _FakeResult:
        document = _FakeDoc()

    class _Converter:
        def convert(self, path: str) -> _FakeResult:
            seen["path"] = path
            assert os.path.exists(path), "解析期间临时文件必须存在"
            return _FakeResult()

    _fake_docling(monkeypatch, _Converter)

    assert _do_extract(b"%PDF-1.4 fake", ".pdf") == "# 解析结果"
    assert not os.path.exists(seen["path"]), (
        "delete=False 的临时文件长期不删，每解析一个 PDF/DOCX 就在系统临时目录留一份原文件"
    )


def test_document_extract_removes_temp_file_on_failure(monkeypatch):
    """解析抛错时也要删干净，而且不能把真正的失败原因盖成 unlink 错误。"""
    from app.core.workflow_engine.executors.document import _do_extract

    seen: dict[str, str] = {}

    class _Converter:
        def convert(self, path: str) -> Any:
            seen["path"] = path
            raise RuntimeError("解析炸了")

    _fake_docling(monkeypatch, _Converter)

    with pytest.raises(RuntimeError, match="解析炸了"):
        _do_extract(b"broken", ".docx")
    assert not os.path.exists(seen["path"]), "失败路径同样不能留下临时文件"


# ============================================================
# #18 executors.__all__ 与注册表一致
# ============================================================
def test_all_exports_every_registered_executor():
    import app.core.workflow_engine.executors as ex

    registered = {type(ex.get_executor(t)).__name__ for t in ex.supported_node_types()}
    exported = set(ex.__all__)

    missing = registered - exported
    assert not missing, f"已注册但 __all__ 里没有：{sorted(missing)}"
    for name in ex.__all__:
        assert hasattr(ex, name), f"__all__ 列了不存在的名字：{name}"


def test_registry_covers_every_dsl_node_type():
    """DSL 声明的节点类型必须都有执行器，否则图能存下去但一跑就 KeyError。"""
    import app.core.workflow_engine.executors as ex
    from app.core.workflow_engine.dsl import NODE_TYPES

    assert NODE_TYPES == set(ex.supported_node_types())


# ============================================================
# #19 邻接索引：outgoing / incoming 不再线性扫全图
# ============================================================
def test_graph_adjacency_index_is_consistent_and_isolated():
    from app.core.workflow_engine.dsl import parse_graph
    from tests.workflow.conftest import make_dsl, make_edge, make_node, python_code

    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_1", "code", python_code("return {'v': 1}")),
            make_node("end_1", "end"),
        ],
        [make_edge("start_1", "code_1"), make_edge("code_1", "end_1")],
    )
    graph = parse_graph(dsl)

    assert [e.target for e in graph.outgoing("start_1")] == ["code_1"]
    assert [e.source for e in graph.incoming("end_1")] == ["code_1"]
    assert graph.outgoing("end_1") == []
    assert graph.incoming("start_1") == []
    # 不存在的节点不能抛 KeyError（索引以节点集初始化，但用 get 兜底）
    assert graph.outgoing("ghost") == []

    # 索引建在 __post_init__ 且返回内部对象：调用方不得就地改
    edge_id = graph.outgoing("start_1")[0].id
    assert edge_id in {e["id"] for e in dsl["edges"]}
    assert len(graph.edges) == 2


def test_topological_order_and_cycle_detection_still_correct():
    """换成 deque 之后语义不能变：拓扑序有效、成环能被发现。"""
    from app.core.workflow_engine.dsl import detect_cycle, parse_graph, topological_order
    from tests.workflow.conftest import make_dsl, make_edge, make_node, python_code

    dsl = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("code_1", "code", python_code("return {'v': 1}")),
            make_node("code_2", "code", python_code("return {'v': 2}")),
            make_node("end_1", "end"),
        ],
        [
            make_edge("start_1", "code_1"),
            make_edge("start_1", "code_2"),
            make_edge("code_1", "end_1"),
            make_edge("code_2", "end_1"),
        ],
    )
    graph = parse_graph(dsl)

    order = topological_order(graph)
    assert set(order) == set(graph.nodes)
    assert len(order) == len(graph.nodes)
    for src, dst in (("start_1", "code_1"), ("code_1", "end_1"), ("code_2", "end_1")):
        assert order.index(src) < order.index(dst), f"拓扑序错误：{src} 应在 {dst} 之前"
    assert not detect_cycle(graph)

    # 有环时必须报出来（parse_graph 会先拒绝成环的 DSL，所以直接构造 GraphSpec）
    from app.core.workflow_engine.dsl import EdgeSpec, GraphSpec, NodeSpec

    cyclic = GraphSpec(
        nodes={
            nid: NodeSpec(id=nid, type="code", title=nid, position={"x": 0, "y": 0}, data={})
            for nid in ("a", "b")
        },
        edges=[EdgeSpec(id="e1", source="a", target="b"), EdgeSpec(id="e2", source="b", target="a")],
        start_id="a",
        end_ids=[],
    )
    cycle = detect_cycle(cyclic)
    assert cycle, "成环的图必须被识别"
    assert set(cycle) == {"a", "b"}
