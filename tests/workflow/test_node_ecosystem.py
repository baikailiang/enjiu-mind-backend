"""Milestone 2：Dify 节点生态测试矩阵（迭代/赋值/分类/提取/文档/列表/工具/回复）。"""
import json

import httpx
import pytest

from app.core.workflow_engine import GraphEngine, WorkflowEventType, parse_graph
from app.core.workflow_engine.errors import ErrorCode, classify
from app.core.workflow_engine.variables import VariablePool
from app.core.workflow_engine.executors import (
    AnswerExecutor,
    DocumentExtractorExecutor,
    ListOperatorExecutor,
    ParameterExtractorExecutor,
    QuestionClassifierExecutor,
    ToolCallExecutor,
    VariableAssignerExecutor,
)
from tests.workflow.conftest import EventCollector, make_dsl, make_edge, make_node, run_graph
from tests.workflow.test_executors import build_ctx, build_node


# ============================================================
# 1. 迭代（Iteration）：嵌套子图 + 并发 + 策略
# ============================================================
def _iteration_dsl(items_expr: str, subgraph: dict, end_ref: str = "{{#it_1.results.0.v#}}", **extra) -> dict:
    data = {"items": items_expr, "subgraph": subgraph, **extra}
    return make_dsl(
        [
            make_node("start_1", "start"),
            make_node("it_1", "iteration", data),
            make_node("end_1", "end", {"outputs": [
                {"name": "count", "value": "{{#it_1.count#}}"},
                {"name": "first", "value": end_ref},
            ]}),
        ],
        [make_edge("start_1", "it_1"), make_edge("it_1", "end_1")],
    )


def _double_subgraph() -> dict:
    return {
        "nodes": [
            {"id": "s", "type": "start", "title": "子开始",
             "data": {"variables": [{"name": "item", "type": "number"}, {"name": "index", "type": "number"}]}},
            {"id": "c", "type": "code", "title": "翻倍",
             "data": {"language": "python3", "code": "def main(variables):\n    return {'v': variables['item'] * 2}\n",
                      "variables": [{"name": "item", "value": "{{#s.item#}}"},
                                    {"name": "index", "value": "{{#s.index#}}"}]}},
            {"id": "e", "type": "end", "title": "子结束", "data": {"outputs": [{"name": "v", "value": "{{#c.v#}}"}]}},
        ],
        "edges": [{"id": "se1", "source": "s", "target": "c"}, {"id": "se2", "source": "c", "target": "e"}],
    }


@pytest.mark.asyncio
async def test_iteration_runs_subgraph_per_item():
    dsl = _iteration_dsl("{{#start_1.nums#}}", _double_subgraph(), concurrency=3)
    dsl["nodes"][0]["data"] = {"variables": [{"name": "nums", "type": "object"}]}
    result, events = await run_graph(dsl, {"nums": [1, 2, 3]})
    assert result.status == "succeeded"
    assert result.outputs["count"] == 3
    assert sorted(r["v"] for r in result.node_states["it_1"].outputs["results"]) == [2, 4, 6]
    assert result.outputs["first"] == 2  # 有序（保持原数组顺序）
    logs = result.node_states["it_1"].step_logs
    assert any("迭代开始" in l["message"] for l in logs)
    assert sum(1 for l in logs if "子项" in l["message"] and "完成" in l["message"]) == 3


@pytest.mark.asyncio
async def test_iteration_input_not_list():
    dsl = _iteration_dsl("{{#start_1.nums#}}", _double_subgraph())
    dsl["nodes"][0]["data"] = {"variables": [{"name": "nums", "type": "string"}]}
    result, _ = await run_graph(dsl, {"nums": "not-a-list"})
    assert result.status == "failed"
    assert result.error_code == ErrorCode.ITERATION_INPUT_NOT_LIST


@pytest.mark.asyncio
async def test_iteration_skip_policy_continues():
    sub = _double_subgraph()
    # 让 index=1 的项失败：子图代码在 index==1 时抛错
    sub["nodes"][1]["data"]["code"] = (
        "def main(variables):\n"
        "    if variables['index'] == 1:\n"
        "        raise RuntimeError('boom at 1')\n"
        "    return {'v': variables['item'] * 2}\n"
    )
    dsl = _iteration_dsl("{{#start_1.nums#}}", sub, error_policy="skip")
    dsl["nodes"][0]["data"] = {"variables": [{"name": "nums", "type": "object"}]}
    result, _ = await run_graph(dsl, {"nums": [1, 2, 3]})
    assert result.status == "succeeded"
    outputs = result.node_states["it_1"].outputs
    assert outputs["count"] == 3 and outputs["error_count"] == 1
    assert "__error__" in outputs["results"][1]
    assert outputs["results"][0] == {"v": 2}


@pytest.mark.asyncio
async def test_iteration_terminate_policy_fails_fast():
    sub = _double_subgraph()
    sub["nodes"][1]["data"]["code"] = (
        "def main(variables):\n"
        "    if variables['index'] == 1:\n"
        "        raise RuntimeError('boom at 1')\n"
        "    return {'v': variables['item'] * 2}\n"
    )
    dsl = _iteration_dsl("{{#start_1.nums#}}", sub, error_policy="terminate")
    dsl["nodes"][0]["data"] = {"variables": [{"name": "nums", "type": "object"}]}
    result, _ = await run_graph(dsl, {"nums": [1, 2, 3]})
    assert result.status == "failed"
    assert result.error_code == ErrorCode.SUBGRAPH_EXECUTION_FAILED
    assert result.error_node_id == "it_1"


@pytest.mark.asyncio
async def test_iteration_timeout_classified():
    sub = {
        "nodes": [
            {"id": "s", "type": "start", "title": "s", "data": {"variables": [{"name": "item", "type": "number"}]}},
            {"id": "c", "type": "code", "title": "慢", "data": {
                "language": "python3", "code": "import time\ndef main(variables):\n    time.sleep(5)\n    return {}\n",
                "timeout": 1}},
            {"id": "e", "type": "end", "title": "e", "data": {}},
        ],
        "edges": [{"id": "se1", "source": "s", "target": "c"}, {"id": "se2", "source": "c", "target": "e"}],
    }
    dsl = _iteration_dsl("{{#start_1.nums#}}", sub, end_ref="{{#it_1.error_count#}}", timeout=3, error_policy="skip")
    dsl["nodes"][0]["data"] = {"variables": [{"name": "nums", "type": "object"}]}
    result, _ = await run_graph(dsl, {"nums": [1]})
    # skip 策略：超时项被记录为错误但整体成功
    assert result.status == "succeeded"
    assert result.outputs["first"] == 1  # error_count
    assert "__error__" in result.node_states["it_1"].outputs["results"][0]


def test_iteration_subgraph_cycle_rejected():
    sub = {
        "nodes": [
            {"id": "s", "type": "start", "title": "s", "data": {}},
            {"id": "c", "type": "code", "title": "c", "data": {"code": "x"}},
            {"id": "e", "type": "end", "title": "e", "data": {}},
        ],
        "edges": [{"id": "e1", "source": "s", "target": "c"}, {"id": "e2", "source": "c", "target": "c"}],
    }
    dsl = _iteration_dsl("[1,2]", sub)
    with pytest.raises(Exception, match="循环依赖"):
        parse_graph(dsl)


# ============================================================
# 2. 变量赋值器（全局变量）
# ============================================================
def _assigner_graph(data: dict) -> dict:
    return {
        "version": "1.0",
        "features": {"global_variables": [{"name": "counter", "type": "number", "value": 10}]},
        "nodes": [
            make_node("start_1", "start"),
            make_node("as_1", "variable_assigner", data),
            make_node("end_1", "end", {"outputs": [{"name": "counter", "value": "{{#_global.counter#}}"}]}),
        ],
        "edges": [make_edge("start_1", "as_1"), make_edge("as_1", "end_1")],
    }


@pytest.mark.asyncio
async def test_assigner_append_number():
    dsl = _assigner_graph({"target": "counter", "action": "append", "value": 5})
    result, _ = await run_graph(dsl)
    assert result.status == "succeeded"
    assert result.outputs == {"counter": 15}


@pytest.mark.asyncio
async def test_assigner_overwrite_and_clear():
    dsl = _assigner_graph({"target": "counter", "action": "overwrite", "value": "42"})
    result, _ = await run_graph(dsl)
    assert result.outputs == {"counter": 42}  # 按声明类型 number 强转

    dsl2 = _assigner_graph({"target": "counter", "action": "clear"})
    result2, _ = await run_graph(dsl2)
    assert result2.outputs == {"counter": None}


@pytest.mark.asyncio
async def test_assigner_undeclared_target():
    dsl = _assigner_graph({"target": "ghost", "action": "overwrite", "value": 1})
    result, _ = await run_graph(dsl)
    assert result.status == "failed"
    assert result.error_code == ErrorCode.VARIABLE_ASSIGN_TARGET_NOT_DECLARED


@pytest.mark.asyncio
async def test_assigner_append_string_concat():
    graph = {
        "version": "1.0",
        "features": {"global_variables": [{"name": "note", "type": "string", "value": "a"}]},
        "nodes": [
            make_node("start_1", "start"),
            make_node("as_1", "variable_assigner", {"target": "note", "action": "append", "value": "b"}),
            make_node("end_1", "end", {"outputs": [{"name": "note", "value": "{{#_global.note#}}"}]}),
        ],
        "edges": [make_edge("start_1", "as_1"), make_edge("as_1", "end_1")],
    }
    result, _ = await run_graph(graph)
    assert result.outputs == {"note": "ab"}


# ============================================================
# 3. 问题分类器：LLM 分类 + 分支路由
# ============================================================
def _mock_llm_text(monkeypatch, text: str):
    import app.core.workflow_engine.executors.llm as llm_mod

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }))

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)


def _classifier_graph() -> dict:
    return make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "q", "type": "string"}]}),
            make_node("cls_1", "question_classifier", {
                "query": "{{#start_1.q#}}", "provider": "custom", "model": "m",
                "api_base": "http://mock.local/v1", "api_key": "k",
                "classes": [
                    {"id": "order", "name": "查订单", "description": "订单相关"},
                    {"id": "chat", "name": "闲聊", "description": "日常聊天"},
                ],
            }),
            make_node("tpl_o", "template", {"template": "订单处理", "variables": []}),
            make_node("tpl_c", "template", {"template": "闲聊处理", "variables": []}),
            make_node("agg_1", "variable_aggregator", {"variables": ["{{#tpl_o.output#}}", "{{#tpl_c.output#}}"]}),
            make_node("end_1", "end", {"outputs": [{"name": "routed", "value": "{{#agg_1.output#}}"},
                                                   {"name": "cat", "value": "{{#cls_1.category#}}"}]}),
        ],
        [
            make_edge("start_1", "cls_1"),
            make_edge("cls_1", "tpl_o", handle="case-order"),
            make_edge("cls_1", "tpl_c", handle="case-chat"),
            make_edge("tpl_o", "agg_1"),
            make_edge("tpl_c", "agg_1"),
            make_edge("agg_1", "end_1"),
        ],
    )


@pytest.mark.asyncio
async def test_classifier_routes_branch(monkeypatch):
    _mock_llm_text(monkeypatch, "查订单")
    result, events = await run_graph(_classifier_graph(), {"q": "我的订单到哪了"})
    assert result.status == "succeeded"
    assert result.outputs == {"routed": "订单处理", "cat": "查订单"}
    assert result.node_states["tpl_c"].status == "skipped"
    assert result.node_states["cls_1"].metadata["branch"] == "case-order"


@pytest.mark.asyncio
async def test_classifier_fuzzy_match(monkeypatch):
    _mock_llm_text(monkeypatch, "分类结果：闲聊（日常对话）")
    result, _ = await run_graph(_classifier_graph(), {"q": "今天天气不错"})
    assert result.outputs["cat"] == "闲聊"


@pytest.mark.asyncio
async def test_classifier_no_match_routes_else(monkeypatch):
    """未命中不再让整次运行失败：branch=else，下游按分支未命中自然跳过。"""
    _mock_llm_text(monkeypatch, "完全无关的输出")
    result, _ = await run_graph(_classifier_graph(), {"q": "x"})
    assert result.status == "succeeded"
    assert result.outputs == {}
    assert result.node_states["tpl_o"].status == "skipped"
    assert result.node_states["tpl_c"].status == "skipped"
    assert result.node_states["cls_1"].metadata["branch"] == "else"
    assert result.node_states["cls_1"].outputs == {"category": "", "category_id": ""}


@pytest.mark.asyncio
async def test_classifier_else_edge_activates(monkeypatch):
    """接了 else 线的图：未命中时 else 下游被激活并产出结果。"""
    _mock_llm_text(monkeypatch, "完全无关的输出")
    dsl = make_dsl(
        [
            make_node("start_1", "start", {"variables": [{"name": "q", "type": "string"}]}),
            make_node("cls_1", "question_classifier", {
                "query": "{{#start_1.q#}}", "provider": "custom", "model": "m",
                "api_base": "http://mock.local/v1", "api_key": "k",
                "classes": [{"id": "order", "name": "查订单", "description": "订单相关"}],
            }),
            make_node("tpl_e", "template", {"template": "兜底处理", "variables": []}),
            make_node("end_1", "end", {"outputs": [{"name": "routed", "value": "{{#tpl_e.output#}}"}]}),
        ],
        [
            make_edge("start_1", "cls_1"),
            make_edge("cls_1", "tpl_e", handle="else"),
            make_edge("tpl_e", "end_1"),
        ],
    )
    result, _ = await run_graph(dsl, {"q": "x"})
    assert result.status == "succeeded"
    assert result.outputs == {"routed": "兜底处理"}
    assert result.node_states["cls_1"].metadata["branch"] == "else"


@pytest.mark.asyncio
async def test_classifier_no_classes_config():
    node = build_node("c", "question_classifier", {"query": "x", "classes": []})
    from app.core.workflow_engine.errors import ClassifiedError

    with pytest.raises(ClassifiedError, match="分类类别"):
        await QuestionClassifierExecutor().execute(build_ctx(node))


# ============================================================
# 4. 参数提取器
# ============================================================
def _extractor_node(fields: list[dict], text: str = ""):
    return build_node("p", "parameter_extractor", {
        "provider": "custom", "model": "m", "api_base": "http://mock.local/v1", "api_key": "k",
        "input": text or "帮我查一下订单 A-1024，金额 88.5 元，已发货",
        "fields": fields,
    })


def _mock_llm_json(monkeypatch, payload: str):
    _mock_llm_text(monkeypatch, payload)


@pytest.mark.asyncio
async def test_extractor_coerces_types(monkeypatch):
    _mock_llm_json(monkeypatch, '{"order_id": "A-1024", "amount": "88.5", "shipped": "true", "tags": ["a"]}')
    pool = VariablePool()
    node = _extractor_node([
        {"name": "order_id", "type": "string", "required": True},
        {"name": "amount", "type": "number", "required": True},
        {"name": "shipped", "type": "boolean"},
        {"name": "tags", "type": "array"},
    ])
    result = await ParameterExtractorExecutor().execute(build_ctx(node, pool))
    assert result.outputs == {"order_id": "A-1024", "amount": 88.5, "shipped": True, "tags": ["a"]}


@pytest.mark.asyncio
async def test_extractor_required_missing(monkeypatch):
    _mock_llm_json(monkeypatch, '{"note": "没有订单号"}')
    node = _extractor_node([{"name": "order_id", "type": "string", "required": True}])
    with pytest.raises(Exception) as exc_info:
        await ParameterExtractorExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.REQUIRED_PARAM_MISSING


@pytest.mark.asyncio
async def test_extractor_schema_mismatch(monkeypatch):
    _mock_llm_json(monkeypatch, "这不是 JSON 输出")
    node = _extractor_node([{"name": "a", "type": "string"}])
    with pytest.raises(Exception) as exc_info:
        await ParameterExtractorExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.EXTRACTION_SCHEMA_MISMATCH


@pytest.mark.asyncio
async def test_extractor_optional_fields_skipped(monkeypatch):
    _mock_llm_json(monkeypatch, '{"order_id": "X"}')
    node = _extractor_node([
        {"name": "order_id", "type": "string", "required": True},
        {"name": "memo", "type": "string"},
    ])
    result = await ParameterExtractorExecutor().execute(build_ctx(node))
    assert result.outputs == {"order_id": "X"}


# ============================================================
# 5. 文档提取器
# ============================================================
def _doc_node(url: str, **extra):
    return build_node("d", "document_extractor", {"url": url, **extra})


def _mock_http_raw(monkeypatch, handler):
    import asyncio as _asyncio

    from app.core.workflow_engine.executors import document as doc_mod
    from app.core.workflow_engine.executors import http as http_mod

    async def _noop(_url):
        return None

    monkeypatch.setattr(http_mod, "_guard_private_host", _noop)
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(doc_mod.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_document_txt_extraction(monkeypatch):
    _mock_http_raw(monkeypatch, lambda request: httpx.Response(200, text="第一行\n\n第二行\n"))
    node = _doc_node("https://cdn.example.com/files/readme.txt")
    result = await DocumentExtractorExecutor().execute(build_ctx(node))
    assert result.outputs["file_type"] == "txt"
    assert "第一行" in result.outputs["text"] and "第二行" in result.outputs["text"]


@pytest.mark.asyncio
async def test_document_unsupported_type():
    node = _doc_node("https://cdn.example.com/files/photo.png")
    with pytest.raises(Exception) as exc_info:
        await DocumentExtractorExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.UNSUPPORTED_FILE_TYPE


@pytest.mark.asyncio
async def test_document_download_timeout(monkeypatch):
    def slow(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    _mock_http_raw(monkeypatch, slow)
    node = _doc_node("https://cdn.example.com/files/big.pdf", timeout=5)
    with pytest.raises(Exception) as exc_info:
        await DocumentExtractorExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.FILE_DOWNLOAD_TIMEOUT


@pytest.mark.asyncio
async def test_document_pdf_without_docling(monkeypatch):
    from app.core.workflow_engine.errors import ClassifiedError

    _mock_http_raw(monkeypatch, lambda request: httpx.Response(200, content=b"%PDF-1.4 fake"))
    import app.core.workflow_engine.executors.document as doc_mod

    def _raise_no_docling(file_bytes, ext):
        raise ClassifiedError(ErrorCode.DOCUMENT_PARSE_ERROR, "解析 .pdf 文档需要 docling 组件（当前运行环境未安装）")

    monkeypatch.setattr(doc_mod, "_do_extract", _raise_no_docling)
    node = _doc_node("https://cdn.example.com/files/doc.pdf")
    with pytest.raises(ClassifiedError) as exc_info:
        await DocumentExtractorExecutor().execute(build_ctx(node))
    assert exc_info.value.code == ErrorCode.DOCUMENT_PARSE_ERROR


@pytest.mark.asyncio
async def test_document_pdf_with_mocked_extractor(monkeypatch):
    _mock_http_raw(monkeypatch, lambda request: httpx.Response(200, content=b"%PDF-1.4 fake"))
    import app.core.workflow_engine.executors.document as doc_mod

    monkeypatch.setattr(doc_mod, "_do_extract", lambda file_bytes, ext: "PDF 提取的正文内容")
    node = _doc_node("https://cdn.example.com/files/doc.pdf", max_chars=500)
    result = await DocumentExtractorExecutor().execute(build_ctx(node))
    assert result.outputs["file_type"] == "pdf"
    assert "PDF 提取的正文" in result.outputs["text"]


# ============================================================
# 6. 列表操作
# ============================================================
@pytest.mark.asyncio
async def test_list_operator_filter_sort_slice_map():
    node = build_node("l", "list_operator", {
        "input": "{{#it.results#}}",
        "filter": {"field": "score", "operator": "gte", "value": 0.5},
        "sort": {"field": "score", "order": "desc"},
        "limit": 2,
        "map_field": "text",
    })
    pool = VariablePool()
    pool.set_node_outputs("it", {"results": [
        {"text": "a", "score": 0.3},
        {"text": "b", "score": 0.9},
        {"text": "c", "score": 0.7},
        {"text": "d", "score": 0.1},
    ]})
    result = await ListOperatorExecutor().execute(build_ctx(node, pool))
    assert result.outputs == {"items": ["b", "c"], "count": 2}
    assert "filter[gte]" in " ".join(result.metadata["steps"])


@pytest.mark.asyncio
async def test_list_operator_input_not_list():
    node = build_node("l", "list_operator", {"input": "{{#x.v#}}"})
    pool = VariablePool()
    pool.set_node_outputs("x", {"v": "oops"})
    with pytest.raises(Exception) as exc_info:
        await ListOperatorExecutor().execute(build_ctx(node, pool))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.LIST_OPERATOR_INPUT_NOT_LIST


# ============================================================
# 7. 工具节点
# ============================================================
def _tool_node(**extra):
    data = {"method": "GET", "url": "http://mock.local/api", "name": "演示工具"}
    data.update(extra)
    return build_node("t", "tool_call", data)


def _mock_tool_client(monkeypatch, handler):
    from app.core.workflow_engine.executors import tool_call as tc_mod

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=transport, *args, **kwargs)

    monkeypatch.setattr(tc_mod.httpx, "AsyncClient", factory)


@pytest.fixture
def bypass_tool_guard(monkeypatch):
    from app.core.workflow_engine.executors import http as http_mod

    async def _noop(_url):
        return None

    monkeypatch.setattr(http_mod, "_guard_private_host", _noop)


@pytest.mark.asyncio
async def test_tool_bearer_auth_and_response_key(monkeypatch, bypass_tool_guard):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"data": {"list": [{"temp": 25}]}, "code": 0})

    _mock_tool_client(monkeypatch, handler)
    node = _tool_node(auth={"type": "bearer", "token": "sk-abc"}, response_key="data.list.0.temp")
    result = await ToolCallExecutor().execute(build_ctx(node))
    assert seen["auth"] == "Bearer sk-abc"
    assert result.outputs["data"] == 25
    assert result.outputs["status_code"] == 200


@pytest.mark.asyncio
async def test_tool_auth_failed(monkeypatch, bypass_tool_guard):
    _mock_tool_client(monkeypatch, lambda request: httpx.Response(401, text="unauthorized"))
    node = _tool_node()
    with pytest.raises(Exception) as exc_info:
        await ToolCallExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.TOOL_AUTH_FAILED


@pytest.mark.asyncio
async def test_tool_timeout(monkeypatch, bypass_tool_guard):
    def slow(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    _mock_tool_client(monkeypatch, slow)
    node = _tool_node(timeout=5)
    with pytest.raises(Exception) as exc_info:
        await ToolCallExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.TOOL_TIMEOUT_ERROR


@pytest.mark.asyncio
async def test_tool_response_key_missing(monkeypatch, bypass_tool_guard):
    _mock_tool_client(monkeypatch, lambda request: httpx.Response(200, json={"other": 1}))
    node = _tool_node(response_key="data.temp")
    with pytest.raises(Exception) as exc_info:
        await ToolCallExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.TOOL_RESPONSE_PARSE_ERROR


@pytest.mark.asyncio
async def test_tool_missing_token_fails_fast():
    node = _tool_node(auth={"type": "bearer", "token": ""})
    with pytest.raises(Exception) as exc_info:
        await ToolCallExecutor().execute(build_ctx(node))
    from app.core.workflow_engine.errors import ClassifiedError

    assert exc_info.value.code == ErrorCode.TOOL_AUTH_FAILED


# ============================================================
# 8. 直接回复（Answer）：流式推送
# ============================================================
@pytest.mark.asyncio
async def test_answer_streams_events(monkeypatch):
    import app.core.workflow_engine.executors.llm as llm_mod

    sse = (
        "data: " + json.dumps({"choices": [{"delta": {"content": "你好，世界"}}]}) + "\n\n"
        + "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}],
                                 "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}) + "\n\n"
        + "data: [DONE]\n\n"
    )
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=sse.encode()))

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
            make_node("ans_1", "answer", {"answer": "回复：{{#llm_1.text#}}"}),
            make_node("end_1", "end", {"outputs": [{"name": "final", "value": "{{#ans_1.answer#}}"}]}),
        ],
        [
            make_edge("start_1", "llm_1"), make_edge("llm_1", "ans_1"), make_edge("ans_1", "end_1"),
        ],
    )
    collector = EventCollector()
    engine = GraphEngine(parse_graph(dsl), {"q": "hi"}, on_event=collector, stream=True, run_id="ans")
    result = await engine.run()
    assert result.status == "succeeded"
    assert result.outputs == {"final": "回复：你好，世界"}
    answers = collector.by_type("answer")
    assert answers, "应发出 answer 流式事件"
    assert "".join(e.payload["chunk"] for e in answers) == "回复：你好，世界"
    # 节点 delta 也在渲染（画布卡片流式效果）
    deltas = [e.payload["delta"] for e in collector.by_type("node.delta") if e.payload["node_id"] == "ans_1"]
    assert "".join(deltas) == "回复：你好，世界"


# ============================================================
# 9. 模板节点：语法 vs 渲染错误分类
# ============================================================
@pytest.mark.asyncio
async def test_template_syntax_error_classified():
    from app.core.workflow_engine.errors import ClassifiedError
    from app.core.workflow_engine.executors.aggregator_template import TemplateExecutor

    node = build_node("t", "template", {"template": "{{ unclosed", "variables": []})
    with pytest.raises(ClassifiedError) as exc_info:
        await TemplateExecutor().execute(build_ctx(node))
    assert exc_info.value.code == ErrorCode.TEMPLATE_SYNTAX_ERROR


# ============================================================
# 10. 单节点沙箱返回错误码
# ============================================================
def test_single_node_classifier_missing_classes(alice_env):
    from tests.workflow.conftest import login_as

    login_as(alice_env, 1)
    resp = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "question_classifier",
        "data": {"query": "x", "classes": []},
        "inputs": {},
    })
    body = resp.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "CLASSIFICATION_PARSE_FAILED"
    assert body["error_suggestion"]


# ============================================================
# 10b. 单节点试跑：带上全局变量声明（features）
# ============================================================
def test_single_node_test_carries_global_variables(alice_env):
    """试跑时把图级 features 带上来，赋值节点与 `{{#_global.x#}}` 才能正常工作。

    试跑是后端**临时造一张单节点图**跑的，不带声明的话：赋值节点必失败（目标变量未声明）、
    引用全局变量也会报「变量引用不存在」—— 而这两件事在整图运行里都是好的，用户会以为是
    自己配错了。这里锁三条：带声明能跑通、引用能取值、**不传时维持原行为**（老客户端兼容）。
    """
    from tests.workflow.conftest import login_as

    login_as(alice_env, 1)
    features = {"global_variables": [{"name": "counter", "type": "number", "value": 10}]}

    # ① 赋值节点：带声明 → 跑通，并按声明类型强转（10 + 5）
    resp = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "variable_assigner",
        "data": {"target": "counter", "action": "append", "value": 5},
        "inputs": {},
        "features": features,
    })
    body = resp.json()
    assert body["status"] == "succeeded", body
    assert body["outputs"] == {"value": 15}

    # ② 引用全局变量：end 节点的输出走变量池解析，能取到声明的初始值
    resp2 = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "end",
        "data": {"outputs": [{"name": "counter", "value": "{{#_global.counter#}}"}]},
        "inputs": {},
        "features": features,
    })
    body2 = resp2.json()
    assert body2["status"] == "succeeded", body2
    assert body2["outputs"] == {"counter": 10}

    # ③ 不带声明：维持改动前的行为（赋值节点报目标变量未声明）
    resp3 = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "variable_assigner",
        "data": {"target": "counter", "action": "append", "value": 5},
        "inputs": {},
    })
    body3 = resp3.json()
    assert body3["status"] == "failed"
    assert body3["error_code"] == "VARIABLE_ASSIGN_TARGET_NOT_DECLARED"


def test_single_node_test_tolerates_dirty_features(alice_env):
    """features 里塞脏数据不能让试跑崩 —— 与整图运行同一口径（认不出来的当没有）。"""
    from tests.workflow.conftest import login_as

    login_as(alice_env, 1)
    resp = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "template",
        "data": {"template": "hi", "variables": []},
        "inputs": {},
        # global_variables 不是列表 / 条目缺 name：都要静默跳过
        "features": {"global_variables": "not-a-list", "other": 1},
    })
    assert resp.json()["status"] == "succeeded"

    resp2 = alice_env.client.post("/workflows/nodes/test", json={
        "node_type": "template",
        "data": {"template": "hi", "variables": []},
        "inputs": {},
        "features": {"global_variables": [{"type": "number"}, None, "x"]},
    })
    assert resp2.json()["status"] == "succeeded"


# ============================================================
# 11. 节点清单完备性
# ============================================================
def test_node_registry_has_17_types():
    from app.core.workflow_engine.executors import supported_node_types

    types = set(supported_node_types())
    expected = {
        "start", "end", "llm", "code", "http_request", "if_else", "variable_aggregator",
        "template", "knowledge_retrieval", "iteration", "variable_assigner",
        "question_classifier", "parameter_extractor", "document_extractor",
        "list_operator", "tool_call", "answer",
    }
    assert types == expected
