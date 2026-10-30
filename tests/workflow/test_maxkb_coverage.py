"""MaxKB 全量工作流覆盖：节点类型、条件运算符、最终输出、循环上下文与多文档。"""
from __future__ import annotations

import pytest

from app.core.workflow_engine.executors.iteration import IterationExecutor
from app.core.workflow_engine.executors.document import DocumentExtractorExecutor
from app.core.workflow_engine.executors.base import NodeExecutionResult
from app.services.maxkb_migration_service import preview_maxkb_snapshot
from tests.workflow.conftest import make_dsl, make_edge, make_node, run_graph
from tests.workflow.test_executors import build_ctx, build_node


def _node(node_id: str, node_type: str, data: dict | None = None, step: str = "") -> dict:
    return {
        "id": node_id,
        "type": node_type,
        "x": 0,
        "y": 0,
        "properties": {"stepName": step or node_id, "node_data": data or {}},
    }


def _start(*fields: str) -> dict:
    return {
        "id": "start-node",
        "type": "start-node",
        "x": 0,
        "y": 0,
        "properties": {
            "stepName": "开始",
            "config": {"fields": [{"label": name, "value": name} for name in fields]},
        },
    }


def _snapshot(nodes: list[dict], edges: list[dict]) -> dict:
    return {"data": {"id": "app", "name": "覆盖测试", "work_flow": {"nodes": nodes, "edges": edges}}}


def _codes(result) -> set[str]:
    return {item.code for item in result.issues}


def test_condition_operator_aliases_and_or_logic():
    snapshot = _snapshot(
        [
            _start("question"),
            _node("cond_1", "condition-node", {
                "branch": [
                    {
                        "id": "b1", "type": "IF", "condition": "or",
                        "conditions": [
                            {"field": ["start-node", "question"], "value": "a", "compare": "contain"},
                            {"field": ["start-node", "question"], "value": "b", "compare": "not_contain"},
                            {"field": ["start-node", "question"], "value": "", "compare": "is_null"},
                            {"field": ["start-node", "question"], "value": "", "compare": "is_not_null"},
                        ],
                    },
                    {"id": "b2", "type": "ELSE", "condition": "and", "conditions": []},
                ],
            }, "判断"),
            _node("llm_1", "ai-chat-node", {"prompt": "{{开始.question}}", "is_result": True}, "回答"),
        ],
        [
            {"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "cond_1"},
            {"id": "e2", "sourceNodeId": "cond_1", "targetNodeId": "llm_1", "sourceHandle": "case-b1"},
        ],
    )
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors, [i.message for i in result.errors]
    cond = next(item for item in result.graph_dsl["nodes"] if item["id"] == "cond_1")
    case = cond["data"]["cases"][0]
    assert case["logical"] == "or"
    assert [item["operator"] for item in case["conditions"]] == [
        "contains", "not_contains", "null", "not_null",
    ]


def test_question_node_and_referencing_reply_as_final_output():
    snapshot = _snapshot(
        [
            _start("question"),
            _node("q_1", "question-node", {"prompt": "{{开始.question}}", "is_result": False}, "问题重构"),
            _node("reply_1", "reply-node", {
                "fields": ["q_1", "directly_return"],
                "content": "",
                "is_result": True,
                "reply_type": "referencing",
            }, "指定回复"),
        ],
        [
            {"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "q_1"},
            {"id": "e2", "sourceNodeId": "q_1", "targetNodeId": "reply_1"},
        ],
    )
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors, [i.message for i in result.errors]
    nodes = {item["id"]: item for item in result.graph_dsl["nodes"]}
    assert nodes["q_1"]["type"] == "llm"
    assert nodes["reply_1"]["data"]["answer"] == "{{#q_1.text#}}"
    end = next(item for item in result.graph_dsl["nodes"] if item["type"] == "end")
    assert end["data"]["outputs"][0]["value"] == "{{#reply_1.answer#}}"


def test_inline_tool_node_is_final_output():
    snapshot = _snapshot(
        [
            _start("question"),
            _node("tool_1", "tool-node", {
                "code": "def build(q):\n    return q.strip()\n",
                "is_result": True,
                "input_field_list": [{"name": "q", "value": ["start-node", "question"]}],
            }, "自定义工具"),
        ],
        [{"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "tool_1"}],
    )
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors, [i.message for i in result.errors]
    tool = next(item for item in result.graph_dsl["nodes"] if item["id"] == "tool_1")
    assert tool["type"] == "code"
    assert "def main(variables):" in tool["data"]["code"]
    end = next(item for item in result.graph_dsl["nodes"] if item["type"] == "end")
    assert end["data"]["outputs"][0]["value"] == "{{#tool_1.result#}}"


def test_variable_aggregation_keeps_named_outputs():
    snapshot = _snapshot(
        [
            _start("question"),
            _node("llm_1", "ai-chat-node", {"prompt": "{{开始.question}}"}, "生成说明"),
            _node("agg_1", "variable-aggregation-node", {
                "strategy": "variable_to_json",
                "group_list": [
                    {"id": "g1", "field": "sys", "variable_list": [{"variable": ["llm_1", "answer"]}]},
                    {"id": "g2", "field": "list", "variable_list": [{"variable": ["llm_1", "answer"]}]},
                ],
            }, "变量聚合"),
            _node("llm_2", "ai-chat-node", {
                "prompt": "{{变量聚合.sys}} / {{变量聚合.list}}", "is_result": True,
            }, "生成页面"),
        ],
        [
            {"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "llm_1"},
            {"id": "e2", "sourceNodeId": "llm_1", "targetNodeId": "agg_1"},
            {"id": "e3", "sourceNodeId": "agg_1", "targetNodeId": "llm_2"},
        ],
    )
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors, [i.message for i in result.errors]
    nodes = {item["id"]: item for item in result.graph_dsl["nodes"]}
    assert nodes["agg_1"]["type"] == "code"
    assert [item["name"] for item in nodes["agg_1"]["data"]["outputs"]] == ["sys", "list"]
    assert "'sys'" in nodes["agg_1"]["data"]["code"]
    assert nodes["llm_2"]["data"]["prompt"] == "{{#agg_1.sys#}} / {{#agg_1.list#}}"


def test_parameter_extraction_maps_field_types():
    snapshot = _snapshot(
        [
            _start("question"),
            _node("ext_1", "parameter-extraction-node", {
                "input_variable": ["start-node", "question"],
                "variable_list": [
                    {"field": "hy", "label": "行业", "desc": "所属行业", "parameter_type": "string"},
                    {"field": "num", "label": "数量", "parameter_type": "int"},
                ],
                "model_params_setting": {"max_tokens": 1024},
            }, "参数提取"),
            _node("llm_1", "ai-chat-node", {"prompt": "{{参数提取.hy}}", "is_result": True}, "回答"),
        ],
        [
            {"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "ext_1"},
            {"id": "e2", "sourceNodeId": "ext_1", "targetNodeId": "llm_1"},
        ],
    )
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors, [i.message for i in result.errors]
    nodes = {item["id"]: item for item in result.graph_dsl["nodes"]}
    assert nodes["ext_1"]["type"] == "parameter_extractor"
    fields = {item["name"]: item for item in nodes["ext_1"]["data"]["fields"]}
    assert fields["hy"]["type"] == "string"
    assert fields["num"]["type"] == "number"
    assert nodes["ext_1"]["data"]["input"] == "{{#start-node.question#}}"


def _loop_snapshot() -> dict:
    return _snapshot(
        [
            _start("question"),
            _node("llm_1", "ai-chat-node", {"prompt": "{{开始.question}}"}, "生成说明"),
            _node("agg_1", "variable-aggregation-node", {
                "group_list": [
                    {"id": "g1", "field": "sys", "variable_list": [{"variable": ["llm_1", "answer"]}]},
                ],
            }, "变量聚合"),
            _node("code_1", "tool-lib-node", {
                "code": "def splitq(text):\n    return text.split()\n",
                "input_field_list": [{"name": "text", "value": ["llm_1", "answer"]}],
            }, "拆分"),
            _node("loop_1", "loop-node", {
                "loop_type": "ARRAY",
                "array": ["code_1", "result"],
                "is_result": True,
                "loop_body": {
                    "nodes": [
                        {"id": "loop-start-node", "type": "loop-start-node",
                         "properties": {"stepName": "循环开始", "config": {"fields": []}}},
                        _node("inner_1", "ai-chat-node", {
                            "prompt": "{{变量聚合.sys}} 第{{循环开始.index}}项：{{循环开始.item}}",
                            "is_result": True,
                        }, "生成页面"),
                    ],
                    "edges": [
                        {"id": "be1", "sourceNodeId": "loop-start-node",
                         "targetNodeId": "inner_1", "sourceAnchorId": "loop-start-node_right"},
                    ],
                },
            }, "循环节点"),
        ],
        [
            {"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "llm_1"},
            {"id": "e2", "sourceNodeId": "llm_1", "targetNodeId": "agg_1"},
            {"id": "e3", "sourceNodeId": "agg_1", "targetNodeId": "code_1"},
            {"id": "e4", "sourceNodeId": "code_1", "targetNodeId": "loop_1"},
        ],
    )


def test_loop_maps_to_iteration_with_outer_context():
    result = preview_maxkb_snapshot(_loop_snapshot())
    assert not result.errors, [i.message for i in result.errors]
    nodes = {item["id"]: item for item in result.graph_dsl["nodes"]}
    loop = nodes["loop_1"]
    assert loop["type"] == "iteration"
    assert loop["data"]["items"] == "{{#code_1.result#}}"
    assert loop["data"]["context"] == {"ctx_1": "{{#agg_1.sys#}}"}
    sub = loop["data"]["subgraph"]
    start = sub["nodes"][0]
    assert start["id"] == "loop_1_start"
    assert [item["name"] for item in start["data"]["variables"]] == ["index", "item", "ctx_1"]
    inner = next(item for item in sub["nodes"] if item["id"] == "inner_1")
    assert inner["data"]["prompt"] == (
        "{{#loop_1_start.ctx_1#}} 第{{#loop_1_start.index#}}项：{{#loop_1_start.item#}}"
    )
    assert [edge["target"] for edge in sub["edges"] if edge["source"] == "inner_1"] == ["loop_1_end"]


def test_application_node_becomes_placeholder():
    snapshot = _snapshot(
        [
            _start("question"),
            _node("app_1", "application-node", {
                "application_id": "other-app",
                "question_reference_address": ["start-node", "question"],
                "is_result": True,
            }, "调用应用"),
        ],
        [{"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "app_1"}],
    )
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors, [i.message for i in result.errors]
    assert "APP_CALL_PLACEHOLDER" in _codes(result)
    node = next(item for item in result.graph_dsl["nodes"] if item["id"] == "app_1")
    assert node["type"] == "code"
    assert node["data"]["variables"][0]["value"] == "{{#start-node.question#}}"


def test_no_is_result_falls_back_to_terminal_node():
    snapshot = _snapshot(
        [
            _start("question"),
            _node("llm_1", "ai-chat-node", {"prompt": "{{开始.question}}", "is_result": False}, "回答"),
        ],
        [{"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "llm_1"}],
    )
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors, [i.message for i in result.errors]
    assert "FALLBACK_FINAL" in _codes(result)
    end = next(item for item in result.graph_dsl["nodes"] if item["type"] == "end")
    assert end["data"]["outputs"][0]["value"] == "{{#llm_1.text#}}"


@pytest.mark.asyncio
async def test_iteration_context_is_passed_into_subgraph():
    subgraph = {
        "version": "1.0",
        "nodes": [
            make_node("s", "start", {"trigger": "user_input", "variables": [
                {"name": "item", "type": "string"},
                {"name": "index", "type": "number"},
                {"name": "prefix", "type": "string"},
            ]}),
            make_node("c", "code", {
                "language": "python3",
                "code": "def main(variables):\n    return {'v': variables['prefix'] + variables['item']}\n",
                "variables": [
                    {"name": "prefix", "value": "{{#s.prefix#}}"},
                    {"name": "item", "value": "{{#s.item#}}"},
                ],
            }),
            make_node("e", "end", {"outputs": [{"name": "v", "value": "{{#c.v#}}"}]}),
        ],
        "edges": [
            {"id": "s1", "source": "s", "target": "c"},
            {"id": "s2", "source": "c", "target": "e"},
        ],
    }
    dsl = make_dsl(
        [
            make_node("start_1", "start", {"trigger": "user_input", "variables": [
                {"name": "items", "type": "object"},
                {"name": "prefix", "type": "string"},
            ]}),
            make_node("it_1", "iteration", {
                "items": "{{#start_1.items#}}",
                "subgraph": subgraph,
                "context": {"prefix": "{{#start_1.prefix#}}"},
            }),
            make_node("end_1", "end", {"outputs": [
                {"name": "answer", "value": "{{#it_1.results#}}"},
            ]}),
        ],
        [
            make_edge("start_1", "it_1"),
            make_edge("it_1", "end_1"),
        ],
    )
    result, _events = await run_graph(dsl, {"items": ["a", "b"], "prefix": "#"})
    assert result.status == "succeeded", result.error
    assert result.node_states["it_1"].outputs["results"] == [{"v": "#a"}, {"v": "#b"}]


@pytest.mark.asyncio
async def test_document_extractor_joins_multiple_documents(monkeypatch):
    async def fake_single(self, ctx, raw):
        text = str(raw)
        return NodeExecutionResult(
            outputs={"text": text, "file_type": "txt", "char_count": len(text)},
            metadata={"url": text},
        )

    monkeypatch.setattr(DocumentExtractorExecutor, "_execute_single", fake_single)
    executor = DocumentExtractorExecutor()
    ctx = build_ctx(build_node("doc_1", "document_extractor", {"url": ["a.txt", "b.txt"]}))
    result = await executor.execute(ctx)
    assert result.outputs["text"] == "a.txt\n\nb.txt"
    assert result.outputs["document_count"] == 2


def test_migrated_loop_workflow_imports_as_draft(alice_env):
    client = alice_env.client
    response = client.post("/workflows/maxkb/import", json={"snapshot": _loop_snapshot()})
    assert response.status_code == 200, response.text
    workflow = response.json()
    assert workflow["is_published"] is False
    graph = client.get(f"/workflows/{workflow['id']}").json()["graph_dsl"]
    types = {item["id"]: item["type"] for item in graph["nodes"]}
    assert types["loop_1"] == "iteration"
    assert types["agg_1"] == "code"


def _configure_models(graph: dict) -> None:
    for node in graph["nodes"]:
        if node["type"] == "llm":
            node["data"].update({
                "provider": "custom",
                "model": "test-model",
                "api_base": "https://example.com/v1",
                "api_key": "test-key",
            })
        if node["type"] == "iteration":
            _configure_models(node["data"]["subgraph"])


def test_migrated_workflow_runs_through_maxkb_adapter(alice_env, monkeypatch):
    from app.core.workflow_engine.executors import llm as wf_llm
    from app.services import workflow_app_service as app_service
    from app.services import workflow_input_service

    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)

    async def fake_chat(cfg, messages, **kwargs):
        return "迁移回答", wf_llm.TokenUsage(), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)

    snapshot = _snapshot(
        [
            _start("question"),
            _node("q_1", "question-node", {"prompt": "{{开始.question}}", "is_result": True}, "回答"),
        ],
        [{"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "q_1"}],
    )
    graph = preview_maxkb_snapshot(snapshot).graph_dsl
    _configure_models(graph)

    client = alice_env.client
    created = client.post("/workflows", json={"name": "迁移后适配层", "graph_dsl": graph})
    assert created.status_code == 200, created.text
    workflow_id = created.json()["id"]
    assert client.post(f"/workflows/{workflow_id}/publish", json={"note": "t"}).status_code == 200
    app = client.post("/apps", json={"workflow_id": workflow_id, "name": "迁移后适配层"})
    assert app.status_code == 201, app.text
    app_id = app.json()["id"]
    token = client.post(f"/apps/{app_id}/token").json()["token"]

    headers = {"Authorization": f"Bearer {token}"}
    chat_id = client.get("/chat/api/open", headers=headers).json()["data"]
    result = client.post(
        f"/chat/api/chat_message/{chat_id}",
        headers=headers,
        json={"message": "你好", "stream": False},
    )
    assert result.status_code == 200, result.text
    assert result.json()["data"]["content"] == "迁移回答"
