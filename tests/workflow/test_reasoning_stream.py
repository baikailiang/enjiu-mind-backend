"""LLM 思考过程：节点输出、reasoning 事件、show_reasoning 开关。"""
from __future__ import annotations

import pytest

from app.core.workflow_engine.executors import llm as wf_llm
from tests.workflow.conftest import make_dsl, make_edge, make_node, run_graph


def _dsl(*, show_reasoning: bool | None = None) -> dict:
    data = {
        "provider": "custom",
        "model": "test-model",
        "api_base": "https://example.com/v1",
        "api_key": "test-key",
        "prompt": "{{#start_1.q#}}",
        "is_result": True,
        "stream": True,
    }
    if show_reasoning is not None:
        data["show_reasoning"] = show_reasoning
    return make_dsl(
        [
            make_node("start_1", "start", {"trigger": "user_input", "variables": [
                {"name": "q", "type": "string"}
            ]}),
            make_node("llm_1", "llm", data),
            make_node("end_1", "end", {"outputs": [
                {"name": "answer", "value": "{{#llm_1.text#}}"},
            ]}),
        ],
        [make_edge("start_1", "llm_1"), make_edge("llm_1", "end_1")],
    )


def _fake_chat(monkeypatch):
    async def fake(cfg, messages, **kwargs):
        emit_reasoning = kwargs.get("emit_reasoning")
        emit_delta = kwargs.get("emit_delta")
        if emit_reasoning:
            emit_reasoning("先想一下")
        if emit_delta:
            emit_delta("答案")
        return "答案", wf_llm.TokenUsage(), "stop"

    monkeypatch.setattr(wf_llm, "chat_completion", fake)


@pytest.mark.asyncio
async def test_llm_outputs_reasoning_and_emits_event(monkeypatch):
    _fake_chat(monkeypatch)
    result, collector = await run_graph(_dsl(), {"q": "你好"})
    assert result.status == "succeeded", result.error
    node = result.node_states["llm_1"]
    assert node.outputs["text"] == "答案"
    assert node.outputs["reasoning_content"] == "先想一下"
    reasoning_events = [event for event in collector.events if event.type == "reasoning"]
    assert reasoning_events
    assert reasoning_events[0].payload["chunk"] == "先想一下"
    assert reasoning_events[0].payload["node_id"] == "llm_1"


@pytest.mark.asyncio
async def test_show_reasoning_false_hides_output_and_event(monkeypatch):
    _fake_chat(monkeypatch)
    result, collector = await run_graph(_dsl(show_reasoning=False), {"q": "你好"})
    assert result.status == "succeeded", result.error
    node = result.node_states["llm_1"]
    assert node.outputs["reasoning_content"] == ""
    assert not [event for event in collector.events if event.type == "reasoning"]


def test_public_sse_emits_reasoning_delta(alice_env, monkeypatch):
    from app.services import workflow_app_service as app_service
    from app.services import workflow_input_service

    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)
    _fake_chat(monkeypatch)

    client = alice_env.client
    workflow = client.post("/workflows", json={
        "name": "思考流式工作流",
        "graph_dsl": _dsl(),
    }).json()
    assert client.post(f"/workflows/{workflow['id']}/publish", json={"note": "t"}).status_code == 200
    app = client.post("/apps", json={"workflow_id": workflow["id"], "name": "思考流式应用"})
    assert app.status_code == 201, app.text
    token = client.post(f"/apps/{app.json()['id']}/token").json()["token"]

    with client.stream(
        "POST",
        f"/public/apps/{token}/invoke?mode=stream",
        json={"inputs": {"q": "你好"}},
    ) as response:
        assert response.status_code == 200, response.text
        text = "".join(response.iter_text())

    assert "reasoning.delta" in text
    assert '"chunk": "先想一下"' in text
    assert "answer.delta" in text
