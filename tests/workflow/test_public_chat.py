"""公开分享页：会话历史、重新生成、停止运行。"""
from __future__ import annotations

import pytest

from app.services import workflow_app_service as app_service
from app.services import workflow_input_service


@pytest.fixture(autouse=True)
def _use_test_db(alice_env, monkeypatch):
    monkeypatch.setattr(app_service, "SessionLocal", alice_env.session_factory)
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)


def _graph() -> dict:
    return {
        "version": "1.0",
        "nodes": [
            {
                "id": "start_1", "type": "start", "title": "开始",
                "position": {"x": 0, "y": 0},
                "data": {"trigger": "user_input", "variables": [
                    {"name": "q", "type": "string", "required": True}
                ]},
            },
            {
                "id": "end_1", "type": "end", "title": "结束",
                "position": {"x": 240, "y": 0},
                "data": {"outputs": [{"name": "result", "value": "{{#start_1.q#}}"}]},
            },
        ],
        "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
        "features": {},
    }


def _make_app(client, name: str) -> tuple[dict, str]:
    wf = client.post("/workflows", json={"name": name, "graph_dsl": _graph()}).json()
    assert client.post(f"/workflows/{wf['id']}/publish", json={"note": "t"}).status_code == 200
    app = client.post("/apps", json={"workflow_id": wf["id"], "name": name})
    assert app.status_code == 201, app.text
    token = client.post(f"/apps/{app.json()['id']}/token").json()["token"]
    return app.json(), token


def _invoke(client, token: str, *, conversation: str, message: str, extra: str = "") -> dict:
    response = client.post(
        f"/public/apps/{token}/invoke?mode=json&conversation_id={conversation}{extra}",
        json={"inputs": {"q": message}},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_public_messages_and_regenerate(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "公开聊天应用")

    first = _invoke(client, token, conversation="c-1", message="第一问")
    assert first["record_id"]
    assert first["knowledge_sources"] == []

    history = client.get(
        f"/public/apps/{token}/messages", params={"conversation_id": "c-1"}
    )
    assert history.status_code == 200, history.text
    messages = history.json()["messages"]
    assert [item["role"] for item in messages] == ["user", "assistant"]
    assert messages[0]["content"] == "第一问"
    assert messages[1]["content"] == "第一问"
    assert messages[1]["record_id"] == first["record_id"]

    rerun = _invoke(
        client, token, conversation="c-1", message="第二问",
        extra=f"&re_chat=true&chat_record_id={first['record_id']}",
    )
    assert rerun["record_id"] == first["record_id"]

    history = client.get(
        f"/public/apps/{token}/messages", params={"conversation_id": "c-1"}
    ).json()["messages"]
    assert len(history) == 2
    assert history[0]["content"] == "第二问"
    assert history[1]["content"] == "第二问"


def test_public_messages_include_sources_and_reasoning(alice_env):
    from app.models.workflow import WfNodeExecution

    client = alice_env.client
    _app, token = _make_app(client, "公开来源应用")
    result = _invoke(client, token, conversation="c-2", message="你好")
    run_id = int(result["run_id"])

    with alice_env.session_factory() as db:
        db.add(WfNodeExecution(
            tenant_id=1,
            run_id=run_id,
            node_id="kb_1",
            node_type="knowledge_retrieval",
            title="知识库检索",
            sequence=1,
            status="succeeded",
            outputs={"results": [
                {"text": "片段", "filename": "a.md", "score": 0.8, "kb_id": 26}
            ]},
        ))
        db.add(WfNodeExecution(
            tenant_id=1,
            run_id=run_id,
            node_id="llm_1",
            node_type="llm",
            title="回答",
            sequence=2,
            status="succeeded",
            outputs={"text": "你好", "reasoning_content": "思考"},
        ))
        db.commit()

    history = client.get(
        f"/public/apps/{token}/messages", params={"conversation_id": "c-2"}
    ).json()["messages"]
    assistant = history[-1]
    assert assistant["reasoning_content"] == "思考"
    assert assistant["knowledge_sources"][0]["filename"] == "a.md"


def test_public_stop_finished_run(alice_env):
    client = alice_env.client
    _app, token = _make_app(client, "公开停止应用")
    result = _invoke(client, token, conversation="c-3", message="你好")
    response = client.post(f"/public/apps/{token}/runs/{result['run_id']}/stop")
    assert response.status_code == 200, response.text
    assert response.json() == {"stopped": False, "status": "succeeded"}
