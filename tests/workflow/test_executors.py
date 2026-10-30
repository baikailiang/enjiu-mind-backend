"""阶段2：节点执行器测试（代码子进程真实执行，LLM/HTTP 用 MockTransport）。"""
import shutil
from typing import Any

import httpx
import pytest

from app.core.workflow_engine.dsl import GraphSpec, NodeSpec
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors import (
    CodeExecutor,
    EndExecutor,
    HttpExecutor,
    IfElseExecutor,
    LlmExecutor,
    StartExecutor,
    TemplateExecutor,
    VariableAggregatorExecutor,
)
from app.core.workflow_engine.executors.base import NodeExecutionContext
from app.core.workflow_engine.variables import VariablePool

HAS_NODE = shutil.which("node") is not None


def build_node(node_id: str, node_type: str, data: dict[str, Any]) -> NodeSpec:
    return NodeSpec(id=node_id, type=node_type, title=node_id, position={"x": 0, "y": 0}, data=data)


def build_ctx(
    node: NodeSpec,
    pool: VariablePool | None = None,
    inputs: dict[str, Any] | None = None,
    stream: bool = False,
) -> NodeExecutionContext:
    graph = GraphSpec(nodes={node.id: node}, edges=[], start_id=node.id, end_ids=[])
    deltas: list[str] = []
    ctx = NodeExecutionContext(
        run_id="t",
        tenant_id=None,
        node=node,
        graph=graph,
        pool=pool or VariablePool(),
        inputs=inputs or {},
        stream_enabled=stream,
    )
    ctx.emit_delta = deltas.append  # type: ignore[method-assign]
    ctx._deltas = deltas  # type: ignore[attr-defined]  供断言
    events: list[tuple[str, dict[str, Any]]] = []
    ctx.emit_event = lambda event_type, payload: events.append((event_type, payload))  # type: ignore[method-assign]
    ctx._events = events  # type: ignore[attr-defined]  供断言（answer 等自定义事件）
    return ctx


# ---------- Start / End ----------
@pytest.mark.asyncio
async def test_start_executor_validates_and_coerces():
    node = build_node("s", "start", {"variables": [
        {"name": "q", "type": "string", "required": True},
        {"name": "n", "type": "number", "required": False, "default": 3},
    ]})
    ctx = build_ctx(node, inputs={"q": "hello", "n": "5"})
    result = await StartExecutor().execute(ctx)
    assert result.outputs == {"q": "hello", "n": 5}

    ctx2 = build_ctx(node, inputs={})
    with pytest.raises(ValueError, match="必填"):
        await StartExecutor().execute(ctx2)


@pytest.mark.asyncio
async def test_end_executor_resolves_refs():
    pool = VariablePool()
    pool.set_node_outputs("code_1", {"v": 42})
    node = build_node("e", "end", {"outputs": [{"name": "result", "value": "{{#code_1.v#}}"}]})
    result = await EndExecutor().execute(build_ctx(node, pool))
    assert result.outputs == {"result": 42}


# ---------- If-Else ----------
@pytest.mark.asyncio
async def test_if_else_branches():
    node = build_node("b", "if_else", {"cases": [
        {"id": "c1", "logical": "and", "conditions": [
            {"left": "{{#start_1.q#}}", "operator": "contains", "right": "退款"},
            {"left": "{{#start_1.n#}}", "operator": "gte", "right": 2},
        ]},
        {"id": "c2", "logical": "or", "conditions": [
            {"left": "{{#start_1.q#}}", "operator": "eq", "right": "hi"},
            {"left": "{{#start_1.n#}}", "operator": "gt", "right": "10"},
        ]},
    ]})
    executor = IfElseExecutor()

    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "申请退款", "n": 3})
    result = await executor.execute(build_ctx(node, pool))
    assert result.metadata["branch"] == "case-c1"
    assert executor.branch_taken(node, result) == "case-c1"

    pool2 = VariablePool()
    pool2.set_node_outputs("start_1", {"q": "hello", "n": 99})
    result2 = await executor.execute(build_ctx(node, pool2))
    assert result2.metadata["branch"] == "case-c2"  # "99" > "10" 数值比较

    pool3 = VariablePool()
    pool3.set_node_outputs("start_1", {"q": "x", "n": 1})
    result3 = await executor.execute(build_ctx(node, pool3))
    assert result3.metadata["branch"] == "else"


@pytest.mark.asyncio
async def test_if_else_unknown_operator():
    node = build_node("b", "if_else", {"cases": [
        {"id": "c", "conditions": [{"left": 1, "operator": "teleport", "right": 2}]}
    ]})
    with pytest.raises(ValueError, match="运算符"):
        await IfElseExecutor().execute(build_ctx(node))


# ---------- Variable Aggregator ----------
@pytest.mark.asyncio
async def test_aggregator_first_found_wins():
    node = build_node("agg", "variable_aggregator", {"variables": [
        "{{#a.v#}}", "{{#b.v#}}", "fallback-text",
    ]})
    pool = VariablePool()
    pool.set_node_outputs("a", {"v": None})
    pool.set_node_outputs("b", {"v": "from-b"})
    result = await VariableAggregatorExecutor().execute(build_ctx(node, pool))
    assert result.outputs == {"output": "from-b"}
    assert result.metadata["chosen"] == "{{#b.v#}}"


@pytest.mark.asyncio
async def test_aggregator_literal_fallback():
    node = build_node("agg", "variable_aggregator", {"variables": ["{{#a.v#}}", "默认值"]})
    pool = VariablePool()  # a 不存在
    result = await VariableAggregatorExecutor().execute(build_ctx(node, pool))
    assert result.outputs == {"output": "默认值"}


@pytest.mark.asyncio
async def test_aggregator_all_missing_raises():
    node = build_node("agg", "variable_aggregator", {"variables": ["{{#a.v#}}", "{{#b.v#}}"]})
    with pytest.raises(ValueError, match="未命中"):
        await VariableAggregatorExecutor().execute(build_ctx(node))


# ---------- Template ----------
@pytest.mark.asyncio
async def test_template_render():
    pool = VariablePool()
    pool.set_node_outputs("code_1", {"v": 7})
    node = build_node("t", "template", {
        "template": "合计：{{ total }} 元，库存 {{ v }}",
        "variables": [
            {"name": "total", "value": 100},
            {"name": "v", "value": "{{#code_1.v#}}"},
        ],
    })
    result = await TemplateExecutor().execute(build_ctx(node, pool))
    assert result.outputs == {"output": "合计：100 元，库存 7"}


@pytest.mark.asyncio
async def test_template_strict_undefined():
    from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

    node = build_node("t", "template", {"template": "{{ missing_var }}", "variables": []})
    with pytest.raises(ClassifiedError, match="渲染失败") as exc_info:
        await TemplateExecutor().execute(build_ctx(node))
    assert exc_info.value.code == ErrorCode.TEMPLATE_RENDER_ERROR


# ---------- Code（真实子进程） ----------
@pytest.mark.asyncio
async def test_code_python_success_and_logs():
    node = build_node("c", "code", {
        "language": "python3",
        "code": (
            "import json\n"
            "def main(variables):\n"
            "    print('working on', variables['x'])\n"
            "    return {'doubled': variables['x'] * 2}\n"
        ),
        "variables": [{"name": "x", "value": 21}],
    })
    result = await CodeExecutor().execute(build_ctx(node))
    assert result.outputs == {"doubled": 42}
    assert any("working on 21" in line for line in result.metadata["logs"])


@pytest.mark.asyncio
async def test_code_python_error_message():
    node = build_node("c", "code", {
        "language": "python3",
        "code": "def main(variables):\n    raise ValueError('boom')\n",
    })
    with pytest.raises(RuntimeError, match="boom"):
        await CodeExecutor().execute(build_ctx(node))


@pytest.mark.asyncio
async def test_code_python_missing_main():
    node = build_node("c", "code", {"language": "python3", "code": "x = 1\n"})
    with pytest.raises(RuntimeError, match="main"):
        await CodeExecutor().execute(build_ctx(node))


@pytest.mark.asyncio
async def test_code_python_timeout():
    node = build_node("c", "code", {
        "language": "python3",
        "code": "import time\ndef main(variables):\n    time.sleep(5)\n    return {}\n",
        "timeout": 1,
    })
    with pytest.raises(TimeoutError, match="超时"):
        await CodeExecutor().execute(build_ctx(node))


@pytest.mark.asyncio
async def test_code_spawn_not_implemented_has_actionable_reason(monkeypatch):
    async def unsupported_subprocess(*args, **kwargs):
        raise NotImplementedError

    monkeypatch.setattr(
        "app.core.workflow_engine.executors.code.asyncio.create_subprocess_exec",
        unsupported_subprocess,
    )
    node = build_node("c", "code", {
        "language": "python3",
        "code": "def main(variables):\n    return {}\n",
    })
    with pytest.raises(ClassifiedError) as exc_info:
        await CodeExecutor().execute(build_ctx(node))
    assert exc_info.value.code == ErrorCode.CODE_RUNTIME_ERROR
    assert "代码还没有开始运行" in exc_info.value.message
    assert "热重载" in exc_info.value.message
    assert "--reload" in exc_info.value.suggestion
    assert "与代码逻辑无关" in exc_info.value.suggestion
    assert exc_info.value.detail == {"phase": "spawn_subprocess", "language": "python3"}


@pytest.mark.asyncio
async def test_code_python_non_dict_wrapped():
    node = build_node("c", "code", {
        "language": "python3",
        "code": "def main(variables):\n    return [1, 2, 3]\n",
    })
    result = await CodeExecutor().execute(build_ctx(node))
    assert result.outputs == {"output": [1, 2, 3]}


@pytest.mark.asyncio
@pytest.mark.skipif(not HAS_NODE, reason="node 运行时不可用")
async def test_code_javascript_success():
    node = build_node("c", "code", {
        "language": "javascript",
        "code": "function main(variables) { return { sum: variables.a + variables.b }; }",
        "variables": [{"name": "a", "value": 2}, {"name": "b", "value": 40}],
    })
    result = await CodeExecutor().execute(build_ctx(node))
    assert result.outputs == {"sum": 42}


@pytest.mark.asyncio
@pytest.mark.skipif(not HAS_NODE, reason="node 运行时不可用")
async def test_code_javascript_error():
    node = build_node("c", "code", {
        "language": "javascript",
        "code": "function main() { throw new Error('js-boom'); }",
    })
    with pytest.raises(RuntimeError, match="js-boom"):
        await CodeExecutor().execute(build_ctx(node))


# ---------- LLM（MockTransport） ----------
def _mock_llm_client(monkeypatch, handler):
    from app.core.workflow_engine.executors import llm as llm_mod

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)


def _llm_node(**overrides: Any) -> NodeSpec:
    data = {
        "provider": "custom",
        "model": "test-model",
        "api_base": "http://mock.local/v1",
        "api_key": "test-key",
        "prompt": "问题：{{#start_1.q#}}",
        "temperature": 0.5,
    }
    data.update(overrides)
    return build_node("l", "llm", data)


@pytest.mark.asyncio
async def test_llm_non_stream(monkeypatch):
    import json as _json

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _json.loads(request.read())
        seen["model"] = payload["model"]
        seen["last_message"] = payload["messages"][-1]["content"]
        seen["auth"] = request.headers["Authorization"]
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        })

    _mock_llm_client(monkeypatch, handler)
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})
    ctx = build_ctx(_llm_node(), pool)
    result = await LlmExecutor().execute(ctx)
    assert seen["model"] == "test-model"
    assert seen["last_message"] == "问题：hi"
    assert seen["auth"] == "Bearer test-key"
    assert result.outputs["text"] == "answer"
    assert result.outputs["finish_reason"] == "stop"
    assert result.usage.total_tokens == 15


@pytest.mark.asyncio
async def test_llm_stream_emits_deltas(monkeypatch):
    sse = (
        'data: {"choices": [{"delta": {"content": "He"}}]}\n\n'
        'data: {"choices": [{"delta": {"content": "llo"}}]}\n\n'
        'data: {"choices": [{"delta": {}, "finish_reason": "stop"}],'
        ' "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse)

    _mock_llm_client(monkeypatch, handler)
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})
    ctx = build_ctx(_llm_node(), pool, stream=True)
    result = await LlmExecutor().execute(ctx)
    assert result.outputs["text"] == "Hello"
    assert ctx._deltas == ["He", "llo"]  # type: ignore[attr-defined]
    assert result.usage.total_tokens == 5


@pytest.mark.asyncio
async def test_llm_is_result_forwards_answer_events(monkeypatch):
    """标了「最终结果」时，生成过程中的增量要同时推给 answer 通道。

    这是最终用户能看到**真**流式的唯一来源：answer / end 节点都在上游跑完之后才执行，
    只能切块假装逐字；只有 LLM 节点拿得到模型真实的 token 流。
    """
    sse = (
        'data: {"choices": [{"delta": {"content": "你"}}]}\n\n'
        'data: {"choices": [{"delta": {"content": "好"}}]}\n\n'
        'data: {"choices": [{"delta": {}, "finish_reason": "stop"}],'
        ' "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}}\n\n'
        "data: [DONE]\n\n"
    ).encode("utf-8")

    _mock_llm_client(monkeypatch, lambda request: httpx.Response(200, content=sse))
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})

    # 标了最终结果 + 流式：每个增量都推一条 answer，且与画布卡片的 delta 一一对应
    ctx = build_ctx(_llm_node(is_result=True), pool, stream=True)
    result = await LlmExecutor().execute(ctx)
    assert result.outputs["text"] == "你好"
    assert ctx._deltas == ["你", "好"]  # type: ignore[attr-defined]
    assert ctx._events == [("answer", {"chunk": "你"}), ("answer", {"chunk": "好"})]  # type: ignore[attr-defined]

    # 未标最终结果：画布卡片照旧，但一条 answer 都不推
    ctx2 = build_ctx(_llm_node(), pool, stream=True)
    await LlmExecutor().execute(ctx2)
    assert ctx2._deltas == ["你", "好"]  # type: ignore[attr-defined]
    assert ctx2._events == []  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_llm_long_memory_injected_when_enabled(monkeypatch):
    import json as _json

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _json.loads(request.read())
        seen["last_message"] = payload["messages"][-1]["content"]
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    _mock_llm_client(monkeypatch, handler)
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})
    ctx = build_ctx(_llm_node(), pool)
    ctx.long_memory = ["用户喜欢蓝色"]  # type: ignore[attr-defined]
    result = await LlmExecutor().execute(ctx)
    assert result.outputs["text"] == "answer"
    assert "<memory-context>" in seen["last_message"]
    assert "用户喜欢蓝色" in seen["last_message"]
    assert "不要反问用户" in seen["last_message"]
    assert "我记得你" in seen["last_message"]


@pytest.mark.asyncio
async def test_llm_long_memory_not_injected_when_empty(monkeypatch):
    import json as _json

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = _json.loads(request.read())
        seen["last_message"] = payload["messages"][-1]["content"]
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    _mock_llm_client(monkeypatch, handler)
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})
    ctx = build_ctx(_llm_node(), pool)
    await LlmExecutor().execute(ctx)
    assert "<memory-context>" not in seen["last_message"]


@pytest.mark.asyncio
async def test_llm_is_result_non_stream_pushes_whole_text_once(monkeypatch):
    """非流式时（没勾「流式输出」）推的是**完整文本一块**，而不是什么都不推。"""
    _mock_llm_client(monkeypatch, lambda request: httpx.Response(200, json={
        "choices": [{"message": {"content": "完整回答"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }))
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})

    ctx = build_ctx(_llm_node(is_result=True, stream=False), pool, stream=True)
    result = await LlmExecutor().execute(ctx)
    assert result.outputs["text"] == "完整回答"
    assert ctx._events == [("answer", {"chunk": "完整回答"})]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_llm_http_error(monkeypatch):
    from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

    _mock_llm_client(monkeypatch, lambda request: httpx.Response(401, text="unauthorized"))
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})
    with pytest.raises(ClassifiedError, match="401") as exc_info:
        await LlmExecutor().execute(build_ctx(_llm_node(), pool))
    assert exc_info.value.code == ErrorCode.LLM_API_ERROR


@pytest.mark.asyncio
async def test_llm_missing_api_key():
    from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

    node = _llm_node(api_key="", provider="nosuchvendor")
    with pytest.raises(ClassifiedError, match="API Key") as exc_info:
        await LlmExecutor().execute(build_ctx(node))
    assert exc_info.value.code == ErrorCode.LLM_CONFIG_ERROR


# ---------- 模型中心解析（LLM 节点从模型中心选模型） ----------
class _FakeDb:
    """`_center_model_config` 用的最小 Session 替身：scalar 直接返回预置记录。"""

    def __init__(self, record: Any) -> None:
        self._record = record

    def scalar(self, _stmt: Any) -> Any:
        return self._record

    def __enter__(self) -> "_FakeDb":
        return self

    def __exit__(self, *args: Any) -> bool:
        return False


def _patch_center_record(monkeypatch, record: Any) -> None:
    from app.db import session as session_mod

    monkeypatch.setattr(session_mod, "SessionLocal", lambda: _FakeDb(record))


def _center_record(**overrides: Any) -> Any:
    from types import SimpleNamespace

    kwargs = {
        "vendor": "cvendor",
        "model_name": "center-model",
        "model_type": "llm",
        "api_base": "https://center.example.com/v1",
        "api_key": "center-key",
    }
    kwargs.update(overrides)
    return SimpleNamespace(**kwargs)


@pytest.mark.asyncio
async def test_llm_resolves_credentials_from_model_center(monkeypatch):
    """从模型中心选模型的节点（带 model_type）：密钥与接口地址来自登记记录。"""
    _patch_center_record(monkeypatch, _center_record())

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        seen["model"] = _json.loads(request.read())["model"]
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    _mock_llm_client(monkeypatch, handler)
    node = _llm_node(
        api_key="", api_base="", provider="cvendor", model="center-model", model_type="llm"
    )
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})
    result = await LlmExecutor().execute(build_ctx(node, pool))

    assert seen["auth"] == "Bearer center-key"
    assert seen["url"].startswith("https://center.example.com/v1")
    assert seen["model"] == "center-model"
    assert result.outputs["text"] == "ok"


@pytest.mark.asyncio
async def test_llm_center_miss_falls_back_to_env(monkeypatch):
    """中心查无记录时不模糊兜底，仍走环境变量 -> 缺密钥的原报错。"""
    from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

    _patch_center_record(monkeypatch, None)
    node = _llm_node(
        api_key="", api_base="", provider="nosuchvendor", model="m", model_type="llm"
    )
    with pytest.raises(ClassifiedError, match="API Key") as exc_info:
        await LlmExecutor().execute(build_ctx(node))
    assert exc_info.value.code == ErrorCode.LLM_CONFIG_ERROR


@pytest.mark.asyncio
async def test_llm_explicit_key_beats_center(monkeypatch):
    """节点手填的 api_key 优先于中心记录（api_base 缺省时仍取中心的地址）。"""
    _patch_center_record(monkeypatch, _center_record())

    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    _mock_llm_client(monkeypatch, handler)
    node = _llm_node(
        api_key="test-key", api_base="", provider="cvendor", model="center-model", model_type="llm"
    )
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hi"})
    await LlmExecutor().execute(build_ctx(node, pool))

    assert seen["auth"] == "Bearer test-key"
    assert seen["url"].startswith("https://center.example.com/v1")


# ---------- HTTP（MockTransport） ----------
def _mock_http_client(monkeypatch, handler):
    from app.core.workflow_engine.executors import http as http_mod

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(http_mod.httpx, "AsyncClient", factory)


def _echo_handler(request: httpx.Request) -> httpx.Response:
    import json as _json

    return httpx.Response(200, json={
        "method": request.method,
        "url": str(request.url),
        "body": _json.loads(request.content.decode() or "null") if request.content else None,
        "auth": request.headers.get("X-Token", ""),
    })


@pytest.mark.asyncio
async def test_http_get_with_params(no_private_guard, monkeypatch):
    _mock_http_client(monkeypatch, _echo_handler)
    node = build_node("h", "http_request", {
        "method": "GET",
        "url": "http://mock.local/api?fixed=1",
        "headers": {"X-Token": "{{#start_1.t#}}"},
        "params": {"page": "{{#start_1.p#}}"},
        "body_type": "none",
    })
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"t": "secret", "p": 2})
    result = await HttpExecutor().execute(build_ctx(node, pool))
    assert result.outputs["status_code"] == 200
    assert result.outputs["json"]["url"] == "http://mock.local/api?fixed=1&page=2"
    assert result.outputs["json"]["auth"] == "secret"


@pytest.mark.asyncio
async def test_http_post_json(no_private_guard, monkeypatch):
    _mock_http_client(monkeypatch, _echo_handler)
    node = build_node("h", "http_request", {
        "method": "POST",
        "url": "http://mock.local/api",
        "body_type": "json",
        "body": {"q": "{{#start_1.q#}}", "n": 1},
    })
    pool = VariablePool()
    pool.set_node_outputs("start_1", {"q": "hello"})
    result = await HttpExecutor().execute(build_ctx(node, pool))
    assert result.outputs["json"]["body"] == {"q": "hello", "n": 1}


@pytest.mark.asyncio
async def test_http_ssrf_blocked(monkeypatch):
    # 不放行防护：默认 settings.URL_ALLOW_PRIVATE_HOSTS=False
    from app.core.config import settings

    monkeypatch.setattr(settings, "URL_ALLOW_PRIVATE_HOSTS", False)
    node = build_node("h", "http_request", {"method": "GET", "url": "http://127.0.0.1:8000/steal"})
    with pytest.raises(ValueError, match="私网"):
        await HttpExecutor().execute(build_ctx(node))


@pytest.mark.asyncio
async def test_http_get_rejects_body(no_private_guard, monkeypatch):
    node = build_node("h", "http_request", {
        "method": "GET", "url": "http://mock.local/x", "body_type": "json", "body": {"a": 1},
    })
    with pytest.raises(ValueError, match="Body"):
        await HttpExecutor().execute(build_ctx(node))
