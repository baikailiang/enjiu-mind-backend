"""Copilot 资源能力：目录签名、深路径引用、生成前资源预检、answer 的 Markdown 通道。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.core.workflow_engine.dsl import parse_graph
from app.models.mcp import McpServer, RegisteredTool
from app.services import workflow_copilot_service as service


def _fake_model(db, model_type, *, tenant_id=None):
    return SimpleNamespace(
        name="测试模型",
        vendor="deepseek",
        model_name="deepseek-flash",
        api_base="https://api.deepseek.com/v1",
        api_key="test-key",
    )


def _catalog(**overrides) -> service._Catalog:
    values = {
        "model": service._CopilotModel(
            name="DeepSeek · deepseek-flash",
            vendor="deepseek",
            model_name="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="test-key",
        ),
        "kb_ids": set(),
        "skill_ids": set(),
        "tool_ids": set(),
        "server_ids": set(),
        "resources_text": "MCP 工具：无",
    }
    values.update(overrides)
    return service._Catalog(**values)


# ---------- B：目录签名 ----------

def test_compact_param_list_marks_required_and_upstream():
    schema = {
        "type": "object",
        "required": ["session_id", "question"],
        "properties": {
            "session_id": {"type": "string"},
            "question": {"type": "string"},
            "limit": {"type": "integer"},
            "options": {"anyOf": [{"type": "object"}]},
        },
    }
    compact = service._compact_param_list(json.dumps(schema))
    assert compact == "session_id:string!(上游) question:string! limit:integer options:object"


def test_compact_param_list_tolerates_dirty_schema():
    assert service._compact_param_list("not-json") == ""
    assert service._compact_param_list({}) == ""
    assert service._compact_param_list(None) == ""


def test_catalog_groups_tools_by_server_and_carries_signature(alice_env, monkeypatch):
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(service, "get_default_model", _fake_model)
    with alice_env.session_factory() as db:
        db.add(
            McpServer(
                id=901,
                tenant_id=1,
                name="SQLBot",
                transport="streamable_http",
                url="http://sqlbot.local/mcp",
            )
        )
        db.add_all(
            [
                RegisteredTool(
                    id=9101,
                    tenant_id=1,
                    mcp_server_id=901,
                    name="SQLBot__login",
                    description="登录 SQLBot 并返回访问 token",
                    input_schema=json.dumps(
                        {
                            "type": "object",
                            "required": ["username", "password"],
                            "properties": {
                                "username": {"type": "string"},
                                "password": {"type": "string"},
                            },
                        }
                    ),
                ),
                RegisteredTool(
                    id=9102,
                    tenant_id=1,
                    mcp_server_id=901,
                    name="SQLBot__ask",
                    description="在已建立的问数会话里提交问题\n返回 SQL 与数据",
                    input_schema=json.dumps(
                        {
                            "type": "object",
                            "required": ["session_id", "question"],
                            "properties": {
                                "session_id": {"type": "string"},
                                "question": {"type": "string"},
                            },
                        }
                    ),
                ),
            ]
        )
        db.commit()

    catalog = service._load_catalog(1, 1)
    text = catalog.resources_text

    # 按 server 分组，工具的说明与参数签名都在
    assert "[SQLBot（server_id=901）]" in text
    assert "tool_id=9101" in text and "说明：登录 SQLBot 并返回访问 token" in text
    assert "username:string!" in text and "password:string!" in text
    assert "session_id:string!(上游)" in text
    # 多行描述被压成一行，避免撑坏目录结构
    assert "返回 SQL 与数据" in text
    assert "说明：在已建立的问数会话里提交问题 返回 SQL 与数据" in text
    # 深路径传参的约定随目录一起下发（不能残留 f-string 式的双倍花括号）
    assert "{{#tool_1.structured.token#}}" in text
    assert "{{{{" not in text


def test_catalog_without_tools_keeps_plain_shape(alice_env, monkeypatch):
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(service, "get_default_model", _fake_model)
    catalog = service._load_catalog(1, 1)
    assert "MCP 工具：无" in catalog.resources_text


# ---------- C：深路径引用 ----------

def _tool_graph(second_arguments: dict) -> dict:
    return {
        "version": "1.0",
        "nodes": [
            {"id": "start_1", "type": "start", "title": "开始",
             "data": {"variables": [{"name": "q", "type": "string"}]}},
            {"id": "tool_1", "type": "tool_call", "title": "登录",
             "data": {"source": "mcp", "server_id": 901, "tool_id": 9101, "arguments": {}}},
            {"id": "tool_2", "type": "tool_call", "title": "提问",
             "data": {"source": "mcp", "server_id": 901, "tool_id": 9102,
                      "arguments": second_arguments}},
            {"id": "end_1", "type": "end", "title": "结束", "data": {"outputs": []}},
        ],
        "edges": [
            {"id": "e1", "source": "start_1", "target": "tool_1"},
            {"id": "e2", "source": "tool_1", "target": "tool_2"},
            {"id": "e3", "source": "tool_2", "target": "end_1"},
        ],
        "features": {},
    }


def test_deep_reference_on_object_output_is_allowed():
    """登录拿 token → 建会话拿 session_id → 提问：对象字段下钻必须过校验。"""
    spec = parse_graph(
        _tool_graph(
            {
                "session_id": "{{#tool_1.structured.session_id#}}",
                "question": "{{#start_1.q#}}",
                "rows": "{{#tool_1.structured.rows.0.id#}}",
            }
        ),
        require_node_config=False,
    )
    service._validate_references(spec)  # 不抛即通过


def test_deep_reference_on_scalar_output_is_still_rejected():
    """标量继续下钻仍然是拼写错误，保持原来的严格校验。"""
    spec = parse_graph(
        _tool_graph({"session_id": "{{#tool_1.text.foo#}}"}),
        require_node_config=False,
    )
    with pytest.raises(service.CopilotError) as excinfo:
        service._validate_references(spec)
    assert excinfo.value.code == "COPILOT_VALIDATION_FAILED"
    assert "tool_1.text.foo" in excinfo.value.message


# ---------- A：生成前资源预检 ----------

def test_preflight_rejects_named_system_missing_from_catalog():
    with pytest.raises(service.CopilotError) as excinfo:
        service._preflight_resources(
            "工作流调用资源列表里的 SQLBot MCP，完成登录/建立问数会话并提交问题",
            _catalog(),
        )
    assert excinfo.value.code == "COPILOT_RESOURCE_MISSING"
    assert "SQLBot" in excinfo.value.message
    assert "MCP 服务" in excinfo.value.suggestion


def test_preflight_rejects_mcp_intent_without_any_tool():
    with pytest.raises(service.CopilotError) as excinfo:
        service._preflight_resources("调用 MCP 工具查询昨天的订单", _catalog())
    assert excinfo.value.code == "COPILOT_RESOURCE_MISSING"


def test_preflight_rejects_kb_intent_without_kb():
    with pytest.raises(service.CopilotError) as excinfo:
        service._preflight_resources("做一个知识库问答工作流", _catalog())
    assert excinfo.value.code == "COPILOT_RESOURCE_MISSING"


def test_preflight_passes_when_resources_exist():
    service._preflight_resources(
        "调用 SQLBot MCP 提问，并用知识库补充",
        _catalog(
            kb_ids={15},
            tool_ids={9101, 9102},
            server_ids={901},
            resources_text="[SQLBot（server_id=901）]\n  - tool_id=9102 name=SQLBot__ask",
        ),
    )


def test_preflight_ignores_plain_mention_of_a_product_name():
    """「用 SQLBot 写个介绍」不是在要求接工具，不能被拦。"""
    service._preflight_resources("用 SQLBot 写个介绍", _catalog())


def test_degraded_hint_flags_silent_downgrade():
    dsl = {"nodes": [{"id": "start_1", "type": "start"}, {"id": "llm_1", "type": "llm"},
                     {"id": "end_1", "type": "end"}]}
    hint = service._degraded_hint(
        "调用 SQLBot MCP 提问",
        dsl,
        _catalog(tool_ids={9102}, server_ids={901}),
    )
    assert "没有工具节点" in hint


def test_degraded_hint_silent_when_graph_uses_the_tool():
    dsl = {"nodes": [{"id": "tool_1", "type": "tool_call"}]}
    assert service._degraded_hint(
        "调用 SQLBot MCP 提问", dsl, _catalog(tool_ids={9102}, server_ids={901})
    ) == ""


# ---------- E：answer 的 Markdown / 图片通道 ----------

def test_answer_node_documents_markdown_and_image_channel():
    assert "answer: data={answer}" in service._NODE_CATALOG
    assert "Markdown" in service._NODE_CATALOG
    assert "![说明](https://...)" in service._NODE_CATALOG


def test_prompts_carry_deep_path_examples_after_fstring_escaping():
    """f-string 里写四个花括号，落到提示词必须恢复成两个 —— 否则模型看到的是转义后的双括号。"""
    assert "{{#tool_1.structured.session_id#}}" in service._SYSTEM_PROMPT
    assert "{{#tool_1.structured.token#}}" in service._NODE_CATALOG
    assert "{{{{" not in service._SYSTEM_PROMPT
    assert "{{{{" not in service._NODE_CATALOG
