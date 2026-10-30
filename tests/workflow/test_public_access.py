"""公开访问控制：页面设置、访问口令、白名单、客户端限额、反馈。"""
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


def _patch(client, app_id: int, **fields):
    response = client.patch(f"/apps/{app_id}", json=fields)
    assert response.status_code == 200, response.text
    return response.json()


def _invoke(client, token: str, message: str, headers: dict | None = None):
    return client.post(
        f"/public/apps/{token}/invoke?mode=json&conversation_id=c-1",
        json={"inputs": {"q": message}},
        headers=headers or {},
    )


def test_page_settings_are_public(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "页面设置应用")
    _patch(
        client, app["id"],
        prologue="你好，我是助手",
        theme_color="#123456",
        show_source=False,
        show_history=False,
        show_reasoning=False,
        disclaimer_text="仅供参考",
    )
    data = client.get(f"/public/apps/{token}").json()
    assert data["prologue"] == "你好，我是助手"
    assert data["theme_color"] == "#123456"
    assert data["show_source"] is False
    assert data["show_history"] is False
    assert data["show_reasoning"] is False
    assert data["disclaimer_text"] == "仅供参考"


def test_access_code_gate(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "访问口令应用")
    _patch(client, app["id"], access_code="secret")

    public = client.get(f"/public/apps/{token}").json()
    assert public["requires_access_code"] is True
    assert _invoke(client, token, "你好").status_code == 401

    bad = client.post(f"/public/apps/{token}/auth", json={"code": "wrong"})
    assert bad.status_code == 403

    ok = client.post(f"/public/apps/{token}/auth", json={"code": "secret"})
    assert ok.status_code == 200, ok.text
    grant = ok.json()["grant"]
    result = _invoke(client, token, "你好", headers={"X-App-Access-Token": grant})
    assert result.status_code == 200, result.text


def test_whitelist_blocks_unknown_client(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "白名单应用")
    _patch(
        client, app["id"],
        whitelist_enabled=True,
        whitelist=["10.0.0.0/8"],
    )
    assert client.get(f"/public/apps/{token}").status_code == 403
    assert _invoke(client, token, "你好").status_code == 403


def test_client_daily_limit(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "客户端限额应用")
    _patch(client, app["id"], client_daily_limit=1)

    first = _invoke(client, token, "你好")
    assert first.status_code == 200, first.text
    second = _invoke(client, token, "再来")
    assert second.status_code == 429, second.text


def test_vote_and_admin_feedback(alice_env):
    client = alice_env.client
    app, token = _make_app(client, "反馈应用")
    result = _invoke(client, token, "你好")
    assert result.status_code == 200, result.text
    record_id = result.json()["record_id"]

    vote = client.post(
        f"/public/apps/{token}/records/{record_id}/vote",
        json={"vote": "dislike", "reason": "答非所问"},
    )
    assert vote.status_code == 200, vote.text
    assert vote.json()["counts"]["dislike"] == 1

    admin = client.get(f"/apps/{app['id']}/votes")
    assert admin.status_code == 200, admin.text
    body = admin.json()
    assert body["counts"]["dislike"] == 1
    assert body["items"][0]["reason"] == "答非所问"
