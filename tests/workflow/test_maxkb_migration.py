"""MaxKB 快照导入：只转换结构，模型/知识库留给编辑器手动配置。"""
from __future__ import annotations

from app.services.maxkb_migration_service import preview_maxkb_snapshot


def _snapshot() -> dict:
    return {
        "data": {
            "id": "maxkb-test-app",
            "name": "MaxKB 测试应用",
            "desc": "迁移测试",
            "work_flow": {
                "nodes": [
                    {
                        "id": "start-node",
                        "type": "start-node",
                        "properties": {
                            "stepName": "开始",
                            "config": {
                                "fields": [
                                    {"label": "用户问题", "value": "question"},
                                    {"label": "文档", "value": "document"},
                                ],
                                "globalFields": [
                                    {"label": "rpId", "value": "rpId"},
                                    {"label": "domain", "value": "domain"},
                                ],
                            },
                        },
                        "x": 0,
                        "y": 0,
                    },
                    {
                        "id": "tool_1",
                        "type": "tool-lib-node",
                        "properties": {
                            "stepName": "专业信息",
                            "node_data": {
                                "code": "import requests\n\ndef getInfo(rpId):\n    return requests.get(f'https://example.com/{rpId}').text\n",
                                "input_field_list": [
                                    {"name": "rpId", "value": ["global", "rpId"]}
                                ],
                            },
                        },
                        "x": 200,
                        "y": 0,
                    },
                    {
                        "id": "reply_1",
                        "type": "reply-node",
                        "properties": {
                            "stepName": "指定回复",
                            "node_data": {"content": "办学方向"},
                        },
                        "x": 400,
                        "y": 0,
                    },
                    {
                        "id": "kb_1",
                        "type": "search-knowledge-node",
                        "properties": {
                            "stepName": "知识库检索",
                            "node_data": {
                                "knowledge_list": [{"name": "学校库"}],
                                "knowledge_setting": {
                                    "top_n": 38,
                                    "similarity": 0.6,
                                    "max_paragraph_char_number": 5000,
                                },
                                "question_reference_address": ["reply_1", "answer"],
                            },
                        },
                        "x": 600,
                        "y": 0,
                    },
                    {
                        "id": "llm_1",
                        "type": "ai-chat-node",
                        "properties": {
                            "stepName": "最终回答",
                            "node_data": {
                                "model_id": "model_1",
                                "system": "你是助手",
                                "prompt": "{{专业信息.result}} / {{参考文档.content}} / {{知识库检索.data}}",
                                "is_result": True,
                                "model_params_setting": {"temperature": 0.7, "max_tokens": 1000},
                            },
                        },
                        "x": 800,
                        "y": 0,
                    },
                ],
                "edges": [
                    {"id": "e1", "sourceNodeId": "start-node", "targetNodeId": "tool_1"},
                    {"id": "e2", "sourceNodeId": "tool_1", "targetNodeId": "reply_1"},
                    {"id": "e3", "sourceNodeId": "reply_1", "targetNodeId": "kb_1"},
                    {"id": "e4", "sourceNodeId": "kb_1", "targetNodeId": "llm_1"},
                ],
            },
        }
    }


def test_preview_maxkb_snapshot_keeps_resources_for_manual_selection(alice_env):
    client = alice_env.client
    response = client.post("/workflows/maxkb/preview", json={"snapshot": _snapshot()})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "MaxKB 测试应用"
    assert body["summary"]["needs_model"] == 1
    assert body["summary"]["needs_kb"] == 1
    issues = {item["code"] for item in body["issues"]}
    assert "TOP_K_CLAMPED" in issues
    # 模型/知识库缺配置不再逐节点重复提示，由前端汇总成一条待办
    assert "MODEL_REQUIRED" not in issues
    assert "KB_REQUIRED" not in issues

    nodes = {node["id"]: node for node in body["graph_dsl"]["nodes"]}
    assert nodes["start-node"]["type"] == "start"
    assert nodes["tool_1"]["type"] == "code"
    assert nodes["llm_1"]["data"]["model"] == ""
    assert nodes["kb_1"]["data"]["kb_id"] == 0
    assert nodes["kb_1"]["data"]["top_k"] == 20
    assert any(node["type"] == "end" and node["data"]["outputs"][0]["name"] == "answer" for node in body["graph_dsl"]["nodes"])
    assert "{{#tool_1.result#}}" in nodes["llm_1"]["data"]["prompt"]


def test_path_like_maxkb_icon_is_replaced_with_default():
    snapshot = _snapshot()
    snapshot["data"]["icon"] = "./favicon.ico"
    result = preview_maxkb_snapshot(snapshot)
    assert result.icon == "🧩"


def test_missing_tool_code_becomes_editable_placeholder():
    snapshot = _snapshot()
    tool = next(n for n in snapshot["data"]["work_flow"]["nodes"] if n["id"] == "tool_1")
    tool["properties"]["node_data"].pop("code")
    result = preview_maxkb_snapshot(snapshot)
    assert not result.errors
    codes = {item.code for item in result.issues}
    assert "TOOL_CODE_MISSING" in codes
    node = next(n for n in result.graph_dsl["nodes"] if n["id"] == "tool_1")
    assert "TODO" in node["data"]["code"]


def test_import_maxkb_snapshot_creates_draft(alice_env):
    client = alice_env.client
    response = client.post("/workflows/maxkb/import", json={"snapshot": _snapshot()})
    assert response.status_code == 200, response.text
    workflow = response.json()
    assert workflow["name"] == "MaxKB 测试应用"
    assert workflow["is_published"] is False
    detail = client.get(f"/workflows/{workflow['id']}")
    assert detail.status_code == 200
    graph = detail.json()["graph_dsl"]
    llm = next(node for node in graph["nodes"] if node["id"] == "llm_1")
    assert llm["data"]["model"] == ""


def test_snapshot_carries_api_inputs_and_file_fields_into_start_variables():
    snapshot = _snapshot()
    nodes = snapshot["data"]["work_flow"]["nodes"]
    nodes.insert(
        1,
        {
            "id": "base-node",
            "type": "base-node",
            "properties": {
                "stepName": "基本信息",
                "node_data": {
                    "file_upload_enable": True,
                    "file_upload_setting": {
                        "document": True,
                        "image": True,
                        "audio": False,
                        "maxFiles": 3,
                    },
                },
                "api_input_field_list": [
                    {
                        "variable": "studentId",
                        "type": "input",
                        "is_required": True,
                        "default_value": "s-1",
                        "desc": "学生 ID",
                    },
                    {
                        "variable": "domain",
                        "type": "input",
                        "is_required": False,
                        "default_value": "http",
                        "desc": "领域",
                    },
                ],
            },
            "x": 0,
            "y": 0,
        },
    )
    result = preview_maxkb_snapshot(snapshot)
    start = next(node for node in result.graph_dsl["nodes"] if node["type"] == "start")
    variables = {item["name"]: item for item in start["data"]["variables"]}
    assert variables["question"]["type"] == "string"
    assert variables["studentId"]["required"] is True
    assert variables["studentId"]["default"] == "s-1"
    assert variables["domain"]["default"] == "http"
    assert variables["document"]["type"] == "document"
    assert variables["image"]["type"] == "image"
    # 多文件上传已支持（文档最多 10 个），不再提示截断
    assert not any(getattr(item, "code", "") == "MULTI_FILE_LIMITED" for item in result.issues)


def test_reasoning_content_switch_is_migrated():
    snapshot = _snapshot()
    llm = next(
        node for node in snapshot["data"]["work_flow"]["nodes"] if node["id"] == "llm_1"
    )
    llm["properties"]["node_data"]["model_setting"] = {"reasoning_content_enable": False}
    result = preview_maxkb_snapshot(snapshot)
    node = next(item for item in result.graph_dsl["nodes"] if item["id"] == "llm_1")
    assert node["data"]["show_reasoning"] is False
