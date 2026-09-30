"""阶段3（加固）：前后端契约对齐与健壮性回归测试。

本文件锁住的是本次「测试-修复」闭环中修掉的缺陷，每一条都对应一个真实故障：

1. answer 节点流式分块丢字（中文回答只推到末尾一小截）；
2. HTTP / 工具节点的 headers / params：前端面板存 `[{key, value}]`，后端只认 dict，
   只要配了任意一个 Header 或查询参数就 AttributeError；
3. HTTP 节点 URL 里已带的查询串被 httpx 的 params= 静默替换掉；
4. 迭代节点 terminate 策略下，某一项失败后其余子图仍在后台继续跑；
5. 工具节点命中 SSRF 防护时落成 INTERNAL_ERROR，看不到真正原因；
6. LLM 接口返回非 JSON 时落成 INTERNAL_ERROR；
7. 失败诊断快照的截断分支写了无效 JSON 拼接，永远走兜底；
8. 停止运行接口缺租户校验（越权）。
"""
import asyncio
import json
from typing import Any

import httpx
import pytest

from app.core.workflow_engine.engine import _truncate_pool_snapshot
from app.core.workflow_engine.errors import ErrorCode, classify
from app.core.workflow_engine.executors import (
    AnswerExecutor,
    HttpExecutor,
    IterationExecutor,
    ToolCallExecutor,
)
from app.core.workflow_engine.executors.answer import _split_chunks
from app.core.workflow_engine.executors.base import NodeExecutionContext, NodeExecutionResult
from app.core.workflow_engine.executors.http import merge_url_params, normalize_key_values
from app.core.workflow_engine.variables import VariablePool
from tests.workflow.conftest import LINEAR_GRAPH, login_as
from tests.workflow.test_executors import build_ctx, build_node

# ============================================================
# 1. answer 节点：流式分块不丢字
# ============================================================
def test_split_chunks_never_loses_characters():
    """分块是纯切分：拼回来必须与原文逐字相等（含无空白的中文长句）。"""
    for text in [
        "",
        "短",
        "这是一段没有任何空格的中文回答内容，用来模拟真实的模型输出。" * 8,
        "a b c " * 100,
        "混合 mixed 文本\u3000全角空格\n换行\t制表",
        "x" * 500,
    ]:
        chunks = _split_chunks(text)
        assert "".join(chunks) == text, f"分块丢字：{text[:40]!r}"


def test_split_chunks_respects_size_and_prefers_whitespace():
    chunks = _split_chunks("hello world " * 20, size=12)
    assert all(len(c) <= 12 for c in chunks)
    # 能在空白处断开时不留半截单词
    assert any(c.endswith(" ") for c in chunks[:-1])


@pytest.mark.asyncio
async def test_answer_node_streams_full_chinese_text():
    """回归：240 字无空格中文，流式块拼起来必须等于全文（旧实现只推最后 48 字）。"""
    text = "这是一段没有任何空格的中文回答内容，用来模拟真实的模型输出。" * 8
    node = build_node("ans", "answer", {"answer": text, "stream": True})
    ctx = build_ctx(node, stream=True)
    answers: list[str] = []
    ctx.emit_event = lambda _type, payload: answers.append(str(payload.get("chunk", "")))  # type: ignore[method-assign]

    result = await AnswerExecutor().execute(ctx)

    assert result.outputs["answer"] == text
    assert "".join(answers) == text
    assert "".join(ctx._deltas) == text  # type: ignore[attr-defined]


# ============================================================
# 2. headers / params 契约：dict 与 [{key, value}] 都要认
# ============================================================
def test_normalize_key_values_accepts_both_shapes():
    assert normalize_key_values({"X-Token": "t"}) == {"X-Token": "t"}
    # 前端面板的形状（types/workflow.ts 的 KeyValueItem[]）
    assert normalize_key_values([{"key": "X-Token", "value": "t"}, {"key": "", "value": "x"}]) == {"X-Token": "t"}
    assert normalize_key_values([["a", 1]]) == {"a": "1"}
    assert normalize_key_values(None) == {}
    assert normalize_key_values([]) == {}


def _mock_http_client(monkeypatch, module, handler):
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)


def _echo_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={
        "method": request.method,
        "url": str(request.url),
        "headers": dict(request.headers),
        "auth": request.headers.get("X-Token", ""),
    })


@pytest.mark.asyncio
async def test_http_node_accepts_frontend_key_value_lists(no_private_guard, monkeypatch):
    """回归：面板存的 headers/params 是数组，旧实现 .items() 直接 AttributeError。"""
    from app.core.workflow_engine.executors import http as http_mod

    _mock_http_client(monkeypatch, http_mod, _echo_handler)
    node = build_node("h", "http_request", {
        "method": "GET",
        "url": "http://mock.local/api",
        "headers": [{"key": "X-Token", "value": "{{#start_1.t#}}"}],
        "params": [{"key": "page", "value": "{{#start_1.p#}}"}],
        "body_type": "none",
    })
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"t": "secret", "p": 2})

    result = await HttpExecutor().execute(build_ctx(node, pool))

    assert result.outputs["status_code"] == 200
    assert result.outputs["json"]["auth"] == "secret"
    assert result.outputs["json"]["url"] == "http://mock.local/api?page=2"


@pytest.mark.asyncio
async def test_tool_node_accepts_frontend_key_value_lists(no_private_guard, monkeypatch):
    from app.core.workflow_engine.executors import tool_call as tool_mod

    _mock_http_client(monkeypatch, tool_mod, _echo_handler)
    node = build_node("tool", "tool_call", {
        "name": "天气",
        "method": "GET",
        "url": "http://mock.local/weather",
        "headers": [{"key": "X-Token", "value": "abc"}],
        "params": [{"key": "city", "value": "北京"}],
        "body_type": "none",
        "auth": {"type": "none"},
    })

    result = await ToolCallExecutor().execute(build_ctx(node))

    assert result.outputs["status_code"] == 200
    assert result.outputs["data"]["url"] == "http://mock.local/weather?city=%E5%8C%97%E4%BA%AC"


# ============================================================
# 2b. 请求头含中文：发请求前拦下，报人话而不是 ascii codec 崩溃
# ============================================================
@pytest.mark.asyncio
async def test_http_node_rejects_chinese_header_with_readable_error(no_private_guard):
    """中文头在 httpx 构建请求时才炸出 'ascii' codec...，这里提前拦成可读提示。"""
    node = build_node("h", "http_request", {
        "method": "GET",
        "url": "http://mock.local/api",
        "headers": [{"key": "X-Trace", "value": "什么是产教融合"}],
        "body_type": "none",
    })
    with pytest.raises(ValueError, match="非 ASCII"):
        await HttpExecutor().execute(build_ctx(node))


@pytest.mark.asyncio
async def test_tool_node_rejects_chinese_header_with_readable_error(no_private_guard):
    node = build_node("tool", "tool_call", {
        "name": "工具",
        "method": "GET",
        "url": "http://mock.local/api",
        "headers": [{"key": "X-标签", "value": "ok"}],
        "body_type": "none",
        "auth": {"type": "none"},
    })
    with pytest.raises(ValueError, match="非 ASCII"):
        await ToolCallExecutor().execute(build_ctx(node))


# ============================================================
# 3. URL 已有查询串 + 配置的 params：合并而不是替换
# ============================================================
def test_merge_url_params_keeps_existing_query():
    url, params = merge_url_params("http://x/api?fixed=1", {"page": "2"})
    assert url == "http://x/api"
    assert params == {"fixed": "1", "page": "2"}

    # 没有配置项时原样返回（不改动 URL）
    assert merge_url_params("http://x/api?fixed=1", {}) == ("http://x/api?fixed=1", {})
    # URL 没有查询串时也不需要改写
    assert merge_url_params("http://x/api", {"page": "2"}) == ("http://x/api", {"page": "2"})


@pytest.mark.asyncio
async def test_http_node_merges_url_query_with_list_params(no_private_guard, monkeypatch):
    from app.core.workflow_engine.executors import http as http_mod

    _mock_http_client(monkeypatch, http_mod, _echo_handler)
    node = build_node("h", "http_request", {
        "method": "GET",
        "url": "http://mock.local/api?fixed=1",
        "headers": [],
        "params": [{"key": "page", "value": "2"}],
        "body_type": "none",
    })

    result = await HttpExecutor().execute(build_ctx(node))

    assert result.outputs["json"]["url"] == "http://mock.local/api?fixed=1&page=2"


# ============================================================
# 4. 迭代节点 terminate：兄弟子图必须被停掉，不留幽灵执行
# ============================================================
class _FakeSubEngine:
    """假子图引擎：index=0 立刻失败，其余挂起，用来观察是否被 stop / cancel。"""

    created: list["_FakeSubEngine"] = []

    def __init__(self, graph: Any, inputs: dict[str, Any], **kwargs: Any) -> None:
        self.inputs = inputs
        self.stopped = False
        _FakeSubEngine.created.append(self)

    async def run(self):
        if self.inputs["index"] == 0:
            raise RuntimeError("子图炸了")
        await asyncio.sleep(30)
        return NodeExecutionResult(outputs={"ok": True})

    def stop(self) -> None:
        self.stopped = True


@pytest.mark.asyncio
async def test_iteration_terminate_stops_sibling_subgraphs(no_private_guard):
    _FakeSubEngine.created = []
    subgraph = {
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
    node = build_node("iter", "iteration", {
        "items": [0, 1, 2],
        "subgraph": subgraph,
        "concurrency": 3,
        "error_policy": "terminate",
    })
    ctx = build_ctx(node)
    ctx.engine_factory = _FakeSubEngine

    with pytest.raises(Exception):
        await IterationExecutor().execute(ctx)

    assert len(_FakeSubEngine.created) == 3, "并发 3 时应同时起 3 个子图"
    assert all(e.stopped for e in _FakeSubEngine.created), "失败后兄弟子图必须被停止"


@pytest.mark.asyncio
async def test_iteration_skip_policy_keeps_going():
    """skip 策略不受上面改动影响：失败项记为 __error__，其余照常返回。"""
    subgraph = {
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
    node = build_node("iter", "iteration", {
        "items": ["a", "b"],
        "subgraph": subgraph,
        "concurrency": 1,
        "error_policy": "skip",
    })

    result = await IterationExecutor().execute(build_ctx(node))

    assert result.outputs["count"] == 2
    assert result.outputs["error_count"] == 0
    assert result.outputs["results"][0]["item"] == "a"


# ============================================================
# 5. 工具节点 SSRF：分类为可读错误而不是 INTERNAL_ERROR
# ============================================================
@pytest.mark.asyncio
async def test_tool_node_private_host_is_classified(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "URL_ALLOW_PRIVATE_HOSTS", False)
    node = build_node("tool", "tool_call", {
        "name": "内网工具", "method": "GET", "url": "http://127.0.0.1:8080/x",
        "headers": [], "params": [], "body_type": "none", "auth": {"type": "none"},
    })

    with pytest.raises(Exception) as excinfo:
        await ToolCallExecutor().execute(build_ctx(node))

    info = classify(excinfo.value, "tool_call")
    assert info.code == ErrorCode.TOOL_RESPONSE_PARSE_ERROR
    assert "私网" in info.message


def test_tool_call_value_error_is_not_internal_error():
    """兜底断言：工具节点的 ValueError 不该落成 INTERNAL_ERROR。"""
    info = classify(ValueError("禁止访问私网地址 127.0.0.1（SSRF 防护）"), "tool_call")
    assert info.code != ErrorCode.INTERNAL_ERROR


# ============================================================
# 6. LLM 返回非 JSON：分类为 LLM_API_ERROR
# ============================================================
@pytest.mark.asyncio
async def test_llm_non_json_response_is_classified(monkeypatch):
    from app.core.workflow_engine.executors import llm as llm_mod

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>502 Bad Gateway</html>")

    _mock_http_client(monkeypatch, llm_mod, handler)
    node = build_node("llm_1", "llm", {
        "provider": "custom", "model": "m",
        "api_base": "http://mock.local/v1", "api_key": "k",
        "prompt": "hi",
    })

    with pytest.raises(Exception) as excinfo:
        await llm_mod.LlmExecutor().execute(build_ctx(node))

    info = classify(excinfo.value, "llm")
    assert info.code == ErrorCode.LLM_API_ERROR
    assert "不是 JSON" in info.message


@pytest.mark.asyncio
async def test_llm_non_object_json_is_classified(monkeypatch):
    from app.core.workflow_engine.executors import llm as llm_mod

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["unexpected"])

    _mock_http_client(monkeypatch, llm_mod, handler)
    node = build_node("llm_1", "llm", {
        "provider": "custom", "model": "m",
        "api_base": "http://mock.local/v1", "api_key": "k",
        "prompt": "hi",
    })

    with pytest.raises(Exception) as excinfo:
        await llm_mod.LlmExecutor().execute(build_ctx(node))

    assert classify(excinfo.value, "llm").code == ErrorCode.LLM_API_ERROR


# ============================================================
# 7. 失败诊断快照：超长输出要真的被截断且不抛异常
# ============================================================
def test_truncate_pool_snapshot_truncates_without_raising():
    pool = VariablePool()
    pool.set_node_outputs("big", {"text": "x" * 5000})
    pool.set_node_outputs("small", {"ok": 1})

    snapshot = _truncate_pool_snapshot(pool, per_node_limit=100)

    assert snapshot["small"] == {"ok": 1}
    assert "_truncated" in snapshot["big"]
    assert len(snapshot["big"]["_truncated"]) == 100
    # 快照本身必须可 JSON 序列化（要写进 wf_node_execution_logs）
    json.dumps(snapshot, ensure_ascii=False)


# ============================================================
# 8. 停止运行：跨租户必须 404
# ============================================================
def test_stop_run_requires_tenant_ownership(api_env):
    from app.core.workflow_engine import runner as wf_runner

    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "停止隔离", "graph_dsl": LINEAR_GRAPH}).json()
    api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""})
    run_id = api_env.client.post(
        f"/workflows/{wf['id']}/run", json={"inputs": {"q": "停"}}
    ).json()["id"]

    # 运行已经结束，注册表里没有句柄 —— 手工塞一条，模拟"仍在跑"
    handle = wf_runner.ActiveRun(run_id)
    wf_runner._ACTIVE_RUNS[run_id] = handle
    try:
        # 同租户可以停
        assert api_env.client.post(f"/workflows/{wf['id']}/runs/{run_id}/stop").status_code == 200

        # 另一个租户（bob）不能停
        login_as(api_env, 2)
        assert api_env.client.post(f"/workflows/{wf['id']}/runs/{run_id}/stop").status_code == 404
    finally:
        wf_runner._ACTIVE_RUNS.pop(run_id, None)


# ============================================================
# 9. 终止事件必须带耗时 / Token（运行历史里的失败记录不能是 0）
# ============================================================
_FAILING_GRAPH = {
    "version": "1.0",
    "nodes": [
        {"id": "start_1", "type": "start", "title": "开始", "position": {"x": 0, "y": 0},
         "data": {"variables": [{"name": "q", "type": "string"}]}},
        {"id": "code_1", "type": "code", "title": "必失败", "position": {"x": 200, "y": 0},
         "data": {
             "language": "python3",
             "code": "def main(variables):\n    raise ValueError('boom')\n",
             "variables": [{"name": "q", "value": "{{#start_1.q#}}"}],
         }},
        {"id": "end_1", "type": "end", "title": "结束", "position": {"x": 400, "y": 0},
         "data": {"outputs": [{"name": "r", "value": "{{#code_1.r#}}"}]}},
    ],
    "edges": [
        {"id": "e1", "source": "start_1", "target": "code_1"},
        {"id": "e2", "source": "code_1", "target": "end_1"},
    ],
    "features": {},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_name", ["native", "langgraph"])
async def test_failed_event_carries_elapsed_and_tokens(engine_name, monkeypatch):
    """两条引擎都要在 workflow.failed 里带 elapsed_time / total_tokens。

    runner._db_finish_run 直接读这两个字段，缺了就会把失败记录的耗时和 Token
    写成 0 —— 而排错恰恰最需要它们。
    """
    from app.core.workflow_engine import GraphEngine, LangGraphEngine, parse_graph
    from tests.workflow.conftest import EventCollector

    engine_cls = GraphEngine if engine_name == "native" else LangGraphEngine
    collector = EventCollector()
    engine = engine_cls(parse_graph(_FAILING_GRAPH), {"q": "x"}, on_event=collector, run_id="fail-run")

    result = await engine.run()

    assert result.status == "failed"
    failed = collector.by_type("workflow.failed")
    assert len(failed) == 1
    payload = failed[0].payload
    assert "elapsed_time" in payload, "失败事件必须带 elapsed_time"
    assert "total_tokens" in payload, "失败事件必须带 total_tokens"
    assert payload["elapsed_time"] >= 0
    assert payload["error_code"]


# ============================================================
# 10. 删除工作流：三张运行表（含诊断日志）都要清干净
# ============================================================
def test_delete_workflow_cascades_run_tables(api_env):
    from sqlalchemy import func, select

    from app.models.workflow import (
        WfNodeExecution,
        WfNodeExecutionLog,
        WfWorkflowRun,
    )

    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "级联删除", "graph_dsl": LINEAR_GRAPH}).json()
    api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""})
    assert api_env.client.post(
        f"/workflows/{wf['id']}/run", json={"inputs": {"q": "级联"}}
    ).status_code == 200

    def _counts() -> tuple[int, int, int]:
        with api_env.session_factory() as db:
            return (
                db.scalar(select(func.count()).select_from(WfWorkflowRun)),
                db.scalar(select(func.count()).select_from(WfNodeExecution)),
                db.scalar(select(func.count()).select_from(WfNodeExecutionLog)),
            )

    runs, execs, logs = _counts()
    assert runs > 0 and execs > 0 and logs > 0, "运行应已落库（含诊断明细）"

    assert api_env.client.delete(f"/workflows/{wf['id']}").status_code == 200

    assert _counts() == (0, 0, 0), "删除工作流后 wf_node_execution_logs 不能留孤儿行"


# ============================================================
# 11. 增量落库：运行进行中就能查到已完成的节点
# ============================================================
_SLOW_GRAPH = {
    "version": "1.0",
    "nodes": [
        {"id": "start_1", "type": "start", "title": "开始", "position": {"x": 0, "y": 0},
         "data": {"variables": [{"name": "q", "type": "string"}]}},
        {"id": "code_1", "type": "code", "title": "慢节点", "position": {"x": 200, "y": 0},
         "data": {
             "language": "python3",
             "code": "import time\ndef main(variables):\n    time.sleep(2)\n    return {'ok': 1}\n",
             "variables": [{"name": "q", "value": "{{#start_1.q#}}"}],
         }},
        {"id": "end_1", "type": "end", "title": "结束", "position": {"x": 400, "y": 0},
         "data": {"outputs": [{"name": "r", "value": "{{#code_1.ok#}}"}]}},
    ],
    "edges": [
        {"id": "e1", "source": "start_1", "target": "code_1"},
        {"id": "e2", "source": "code_1", "target": "end_1"},
    ],
    "features": {},
}


@pytest.mark.asyncio
async def test_node_executions_are_persisted_incrementally(api_env):
    """回归：运行进行中就该查到已完成的节点记录。

    旧实现把落库队列留到 engine.run() 返回后才一次性排空，于是运行期间数据库里
    一条节点记录都没有；进程若中途崩溃，这次运行连明细都不会留下。
    """
    from sqlalchemy import select

    from app.core.workflow_engine import runner as wf_runner
    from app.models.workflow import WfNodeExecution

    handle = await wf_runner.start_run(
        graph_dsl=_SLOW_GRAPH,
        inputs={"q": "x"},
        tenant_id=1,
        user_id=1,
        workflow_id=1,
        source="draft",
        trigger="test",
        stream=False,
    )

    seen: list[str] = []
    try:
        for _ in range(80):
            with api_env.session_factory() as db:
                seen = list(
                    db.execute(
                        select(WfNodeExecution.node_id).where(WfNodeExecution.run_id == handle.run_id)
                    ).scalars()
                )
            if seen:
                break
            await asyncio.sleep(0.05)

        assert seen, "运行尚未结束时就应该能查到节点执行记录（增量落库）"
        assert not handle.finished.is_set(), "此时运行应该还在进行（慢节点未结束）"
    finally:
        await handle.finished.wait()

    # 结束后三张表齐全
    with api_env.session_factory() as db:
        final = list(
            db.execute(
                select(WfNodeExecution.node_id).where(WfNodeExecution.run_id == handle.run_id)
            ).scalars()
        )
    assert set(final) == {"start_1", "code_1", "end_1"}


# ============================================================
# 12. features.global_variables 的端到端契约
# ============================================================
def test_features_global_variables_survive_api_roundtrip(api_env):
    """创建 -> 读取 -> 发布 -> 运行，features 全程不丢。

    前端编辑器此前 `toGraph()` 写死 `features: {}`，只要保存过一次就把这段配置
    清空，变量赋值节点从此永远报「目标变量未声明」。这条用例锁住后端侧的契约：
    存进去的 features 必须原样回来，并且真的参与执行（counter 10 + 5 = 15）。
    """
    from tests.workflow.conftest import make_dsl, make_edge, make_node

    graph = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("as_1", "variable_assigner", {"target": "counter", "action": "append", "value": 5}),
            make_node("end_1", "end", {"outputs": [{"name": "counter", "value": "{{#_global.counter#}}"}]}),
        ],
        [make_edge("start_1", "as_1"), make_edge("as_1", "end_1")],
    )
    graph["features"] = {"global_variables": [{"name": "counter", "type": "number", "value": 10}]}

    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "全局变量契约", "graph_dsl": graph}).json()

    detail = api_env.client.get(f"/workflows/{wf['id']}").json()
    globals_decl = detail["graph_dsl"]["features"]["global_variables"]
    assert globals_decl == [{"name": "counter", "type": "number", "value": 10}]

    assert api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""}).status_code == 200
    run = api_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {}}).json()

    assert run["status"] == "succeeded", run
    assert run["outputs"] == {"counter": 15}


def test_assigner_without_declared_global_reports_actionable_error(api_env):
    """未声明的目标变量：运行失败并给出 VARIABLE_ASSIGN_TARGET_NOT_DECLARED。"""
    from tests.workflow.conftest import make_dsl, make_edge, make_node

    graph = make_dsl(
        [
            make_node("start_1", "start"),
            make_node("as_1", "variable_assigner", {"target": "ghost", "action": "overwrite", "value": 1}),
            make_node("end_1", "end", {"outputs": [{"name": "v", "value": "{{#as_1.value#}}"}]}),
        ],
        [make_edge("start_1", "as_1"), make_edge("as_1", "end_1")],
    )

    login_as(api_env, 1)
    wf = api_env.client.post("/workflows", json={"name": "未声明目标", "graph_dsl": graph}).json()
    api_env.client.post(f"/workflows/{wf['id']}/publish", json={"note": ""})
    run = api_env.client.post(f"/workflows/{wf['id']}/run", json={"inputs": {}}).json()

    assert run["status"] == "failed"
    assert run["error_code"] == ErrorCode.VARIABLE_ASSIGN_TARGET_NOT_DECLARED
    assert run["error_node_id"] == "as_1"
