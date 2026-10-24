"""P2 工具调用循环、资源澄清和兼容回退测试。"""
from __future__ import annotations

import json

import pytest

from app.core import request_limits
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import TokenUsage
from app.core.workflow_engine.executors.skill_agent.llm_tools import ToolCall, ToolTurn
from app.services import workflow_copilot_service as service
from tests.workflow.conftest import LINEAR_GRAPH


def _catalog():
    return service._Catalog(
        model=service._CopilotModel(
            name="测试模型",
            vendor="deepseek",
            model_name="deepseek-flash",
            api_base="https://api.deepseek.com/v1",
            api_key="test-key",
        ),
        kb_ids=set(),
        skill_ids=set(),
        tool_ids=set(),
        server_ids=set(),
        resources_text="无",
    )


def _graph():
    return json.loads(json.dumps(LINEAR_GRAPH))


def _meta():
    return {"name": "P2 测试", "description": "", "icon": "🤖"}


def _op_result(**kwargs):
    result = service._apply_ops(
        current_graph=kwargs["current_graph"],
        ops=[{"op": "update_node", "node_id": "code_1", "title": "兼容模式标题"}],
        catalog=kwargs["catalog"],
        current_meta=kwargs["current_meta"],
    )
    result.summary = "兼容模式修改代码节点标题"
    result.prompt_tokens = 10
    result.completion_tokens = 5
    return result


@pytest.mark.asyncio
async def test_agent_tool_loop_reads_applies_and_summarizes(monkeypatch):
    turns = []

    async def fake_chat(cfg, messages, tools, **kwargs):
        turns.append(messages)
        if len(turns) == 1:
            return ToolTurn(
                tool_calls=[ToolCall(id="call_1", name="get_graph_summary", arguments="{}")],
                usage=TokenUsage(prompt_tokens=11, completion_tokens=2),
            )
        if len(turns) == 2:
            return ToolTurn(
                tool_calls=[
                    ToolCall(
                        id="call_2",
                        name="apply_graph_ops",
                        arguments=json.dumps(
                            {
                                "summary": "修改代码节点标题",
                                "ops": [
                                    {
                                        "op": "update_node",
                                        "node_id": "code_1",
                                        "title": "工具修改后的标题",
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    )
                ],
                usage=TokenUsage(prompt_tokens=13, completion_tokens=5),
            )
        return ToolTurn(
            content="已修改代码节点标题。",
            usage=TokenUsage(prompt_tokens=7, completion_tokens=3),
        )

    monkeypatch.setattr(service, "chat_with_tools", fake_chat)
    emitted = []

    async def on_ops(ops):
        emitted.extend(ops)

    result = await service._generate_ops_with_tools(
        prompt="把代码节点标题改成工具修改后的标题",
        catalog=_catalog(),
        current_graph=_graph(),
        current_meta=_meta(),
        scope_node_id=None,
        history=[],
        base_revision=0,
        on_ops=on_ops,
    )

    assert result.graph["nodes"][1]["title"] == "工具修改后的标题"
    assert result.summary == "已修改代码节点标题。"
    assert [op["op"] for op in result.ops] == ["update_node"]
    assert [op["op"] for op in emitted] == ["update_node"]
    assert result.prompt_tokens == 31
    assert result.completion_tokens == 10
    assert any(message.get("role") == "tool" for message in turns[1])


@pytest.mark.asyncio
async def test_agent_ask_user_pauses_with_question_and_options(monkeypatch):
    async def fake_chat(cfg, messages, tools, **kwargs):
        return ToolTurn(
            tool_calls=[
                ToolCall(
                    id="call_ask",
                    name="ask_user",
                    arguments=json.dumps(
                        {"question": "要修改哪个节点？", "options": ["代码节点", "结束节点"]},
                        ensure_ascii=False,
                    ),
                )
            ],
            usage=TokenUsage(prompt_tokens=8, completion_tokens=4),
        )

    monkeypatch.setattr(service, "chat_with_tools", fake_chat)

    with pytest.raises(service._ClarificationRequested) as exc_info:
        await service._generate_ops_with_tools(
            prompt="改一下节点",
            catalog=_catalog(),
            current_graph=_graph(),
            current_meta=_meta(),
            scope_node_id=None,
            history=[],
        )

    assert exc_info.value.question == "要修改哪个节点？"
    assert exc_info.value.options == ["代码节点", "结束节点"]
    assert exc_info.value.prompt_tokens == 8
    assert exc_info.value.completion_tokens == 4


def test_scoped_tool_loop_can_update_node_added_in_previous_call():
    current = _graph()
    protected = {str(node["id"]) for node in current["nodes"]}
    first = service._apply_ops(
        current_graph=current,
        ops=[
            {
                "op": "add_node",
                "temp_id": "new_template",
                "node": {
                    "type": "template",
                    "title": "模板",
                    "data": {"template": "hello", "variables": []},
                },
            },
            {"op": "add_edge", "edge": {"source": "code_1", "target": "new_template"}},
        ],
        catalog=_catalog(),
        current_meta=_meta(),
        scope_node_id="code_1",
        scope_protected_ids=protected,
    )
    new_id = next(node["id"] for node in first.graph["nodes"] if node["id"] not in protected)

    second = service._apply_ops(
        current_graph=first.graph,
        ops=[{"op": "update_node", "node_id": new_id, "title": "模板（已更新）"}],
        catalog=_catalog(),
        current_meta=_meta(),
        scope_node_id="code_1",
        scope_protected_ids=protected,
    )

    node = next(item for item in second.graph["nodes"] if item["id"] == new_id)
    assert node["title"] == "模板（已更新）"


def test_tool_unsupported_falls_back_to_structured_ops(alice_env, monkeypatch):
    request_limits.get_copilot_limiter().reset()
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(service, "_load_catalog", lambda tenant_id, user_id=None: _catalog())

    async def unsupported(cfg, messages, tools, **kwargs):
        raise ClassifiedError(
            ErrorCode.SKILL_AGENT_UNSUPPORTED_PROTOCOL,
            "端点不支持工具调用",
            suggestion="换一个支持 function calling 的模型",
        )

    async def fake_ops(**kwargs):
        return _op_result(**kwargs)

    monkeypatch.setattr(service, "chat_with_tools", unsupported)
    monkeypatch.setattr(service, "_generate_ops", fake_ops)
    client = alice_env.client

    wf = client.post(
        "/workflows",
        json={"name": "P2 回退测试", "graph_dsl": _graph()},
    ).json()
    created = client.post(
        "/workflows/copilot/sessions",
        json={
            "prompt": "改标题",
            "mode": "edit",
            "workflow_id": wf["id"],
            "client_session_id": "p2-fallback-1",
        },
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]

    with client.stream("POST", f"/workflows/copilot/sessions/{sid}/stream") as stream:
        assert stream.status_code == 200
        text = "".join(stream.iter_text())

    assert "当前模型未启用工具调用" in text
    assert "event: graph.preview" in text
    preview = client.get(f"/workflows/copilot/sessions/{sid}").json()
    assert preview["status"] == "preview"
    assert preview["working_graph"]["nodes"][1]["title"] == "兼容模式标题"


@pytest.mark.asyncio
async def test_clarification_event_is_emitted_before_active_status(alice_env, monkeypatch):
    request_limits.get_copilot_limiter().reset()
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    wf = client.post(
        "/workflows",
        json={"name": "P2 澄清顺序测试", "graph_dsl": _graph()},
    ).json()
    created = client.post(
        "/workflows/copilot/sessions",
        json={
            "prompt": "改一下节点",
            "mode": "edit",
            "workflow_id": wf["id"],
            "client_session_id": "p2-clarify-order-1",
        },
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]

    async def ask(**kwargs):
        raise service._ClarificationRequested(
            "要修改哪个节点？",
            ["代码节点", "结束节点"],
            prompt_tokens=1,
            completion_tokens=1,
        )

    monkeypatch.setattr(service, "_generate_ops_with_tools", ask)
    order = []
    original_set = service._set_session
    original_emit = service._emit

    def spy_set(session_id, **fields):
        if fields.get("status") == service.COPILOT_STATUS_ACTIVE:
            order.append("active")
        return original_set(session_id, **fields)

    async def spy_emit(session_id, event_type, data):
        if event_type == "copilot.clarification":
            order.append("clarification")
        return await original_emit(session_id, event_type, data)

    monkeypatch.setattr(service, "_set_session", spy_set)
    monkeypatch.setattr(service, "_emit", spy_emit)

    # 直接跑生成轮：状态 active 必须晚于 clarification 事件落库，
    # 否则 SSE 轮询会先看到终态并合成 session.done，把澄清问题漏掉。
    await service._run_edit_turn(service._session_snapshot(sid), _catalog())

    assert order[:2] == ["clarification", "active"]


def test_agent_clarification_then_user_answer_continues(alice_env, monkeypatch):
    request_limits.get_copilot_limiter().reset()
    monkeypatch.setattr(service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(service, "_load_catalog", lambda tenant_id, user_id=None: _catalog())

    async def ask_user(cfg, messages, tools, **kwargs):
        return ToolTurn(
            tool_calls=[
                ToolCall(
                    id="ask_1",
                    name="ask_user",
                    arguments=json.dumps(
                        {"question": "要修改哪个节点？", "options": ["代码节点", "结束节点"]},
                        ensure_ascii=False,
                    ),
                )
            ],
            usage=TokenUsage(prompt_tokens=9, completion_tokens=3),
        )

    monkeypatch.setattr(service, "chat_with_tools", ask_user)
    client = alice_env.client
    wf = client.post(
        "/workflows",
        json={"name": "P2 澄清测试", "graph_dsl": _graph()},
    ).json()
    created = client.post(
        "/workflows/copilot/sessions",
        json={
            "prompt": "改一下节点",
            "mode": "edit",
            "workflow_id": wf["id"],
            "client_session_id": "p2-clarify-1",
        },
    )
    assert created.status_code == 200, created.text
    sid = created.json()["id"]

    with client.stream("POST", f"/workflows/copilot/sessions/{sid}/stream") as stream:
        assert stream.status_code == 200
        text = "".join(stream.iter_text())
    assert "event: copilot.clarification" in text
    assert "event: session.done" in text

    detail = client.get(f"/workflows/copilot/sessions/{sid}").json()
    assert detail["status"] == "active"
    assert detail["messages"][-1]["content"].startswith("要修改哪个节点？")
    assert "可选项：代码节点 / 结束节点" in detail["messages"][-1]["content"]
    assert detail["clarification"] == {
        "question": "要修改哪个节点？",
        "options": ["代码节点", "结束节点"],
    }
    assert detail["turns"] == []
    assert client.get(f"/workflows/{wf['id']}").json()["revision"] == 0

    turns = []

    async def apply_then_finish(cfg, messages, tools, **kwargs):
        turns.append(messages)
        if len(turns) == 1:
            return ToolTurn(
                tool_calls=[
                    ToolCall(
                        id="apply_1",
                        name="apply_graph_ops",
                        arguments=json.dumps(
                            {
                                "summary": "按用户回答修改代码节点",
                                "ops": [
                                    {
                                        "op": "update_node",
                                        "node_id": "code_1",
                                        "title": "按回答修改后的标题",
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        ),
                    )
                ],
                usage=TokenUsage(prompt_tokens=12, completion_tokens=4),
            )
        return ToolTurn(
            content="已按回答修改代码节点。",
            usage=TokenUsage(prompt_tokens=6, completion_tokens=2),
        )

    monkeypatch.setattr(service, "chat_with_tools", apply_then_finish)
    follow = client.post(
        f"/workflows/copilot/sessions/{sid}/messages",
        json={"prompt": "代码节点"},
    )
    assert follow.status_code == 200, follow.text
    assert follow.json()["status"] == "pending"
    after_seq = detail["last_seq"]

    with client.stream(
        "POST",
        f"/workflows/copilot/sessions/{sid}/stream?after_seq={after_seq}",
    ) as stream:
        assert stream.status_code == 200
        text2 = "".join(stream.iter_text())
    assert "event: graph.preview" in text2
    assert "event: session.preview" in text2

    preview = client.get(f"/workflows/copilot/sessions/{sid}").json()
    assert preview["status"] == "preview"
    assert preview["working_graph"]["nodes"][1]["title"] == "按回答修改后的标题"
    assert client.get(f"/workflows/{wf['id']}").json()["revision"] == 0
