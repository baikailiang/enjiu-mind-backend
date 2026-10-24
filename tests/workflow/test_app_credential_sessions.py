"""扫码创建钉钉/飞书应用的临时会话：Redis 状态 + 平台轮询。"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.services import app_credential_session_service as service


def _graph() -> dict:
    return {
        "version": "1.0",
        "nodes": [
            {
                "id": "start_1",
                "type": "start",
                "title": "开始",
                "position": {"x": 0, "y": 0},
                "data": {
                    "trigger": "user_input",
                    "variables": [{"name": "query", "type": "string"}],
                },
            },
            {
                "id": "end_1",
                "type": "end",
                "title": "结束",
                "position": {"x": 240, "y": 0},
                "data": {"outputs": []},
            },
        ],
        "edges": [{"id": "e1", "source": "start_1", "target": "end_1"}],
        "features": {},
    }


def _make_app(client, *, name: str = "扫码创建应用") -> dict:
    wf = client.post(
        "/workflows", json={"name": name, "graph_dsl": _graph()}
    ).json()
    assert client.post(
        f"/workflows/{wf['id']}/publish", json={"note": "test"}
    ).status_code == 200
    return client.post(
        "/apps", json={"workflow_id": wf["id"], "name": name}
    ).json()


class FakeRedis:
    def __init__(self, store: dict[str, str]):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def ping(self):
        return True

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, *keys):
        for key in keys:
            self.store.pop(key, None)
        return 1


@pytest.fixture
def fake_redis(monkeypatch):
    store: dict[str, str] = {}
    monkeypatch.setattr(service, "_redis_client", lambda: FakeRedis(store))
    return store


@pytest.fixture
def fake_dingtalk(monkeypatch):
    polls = iter(
        [
            {"errcode": 0, "status": "WAITING"},
            {
                "errcode": 0,
                "status": "SUCCESS",
                "client_id": "cli_ding",
                "client_secret": "sec_ding",
            },
        ]
    )

    async def fake_post_json(url, body):
        if url.endswith("/init"):
            return {"errcode": 0, "nonce": "nonce-1"}
        if url.endswith("/begin"):
            return {
                "errcode": 0,
                "device_code": "device-1",
                "verification_uri_complete": "https://qr.example/ding",
                "expires_in": 600,
                "interval": 1,
            }
        if url.endswith("/poll"):
            return next(polls)
        raise AssertionError(url)

    monkeypatch.setattr(service, "_post_json", fake_post_json)


@pytest.fixture
def fake_feishu(monkeypatch):
    polls = iter(
        [
            {"error": "authorization_pending"},
            {"client_id": "cli_feishu", "client_secret": "sec_feishu"},
        ]
    )

    async def fake_post_form(url, body):
        action = body.get("action")
        if action == "init":
            return {"supported_auth_methods": ["client_secret"]}
        if action == "begin":
            return {
                "device_code": "device-f",
                "verification_uri_complete": "https://accounts.feishu.cn/qr?x=1",
                "expires_in": 600,
                "interval": 1,
            }
        if action == "poll":
            return next(polls)
        raise AssertionError(action)

    monkeypatch.setattr(service, "_post_form", fake_post_form)


def test_dingtalk_scan_creates_and_returns_credentials(
    alice_env, fake_redis, fake_dingtalk
):
    client = alice_env.client
    app = _make_app(client)

    created = client.post(f"/apps/{app['id']}/dingtalk/create-app")
    assert created.status_code == 200, created.text
    data = created.json()
    assert data["qr_url"] == "https://qr.example/ding"
    assert data["session_id"]

    pending = client.get(
        f"/apps/{app['id']}/dingtalk/create-app/{data['session_id']}"
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "waiting"

    success = client.get(
        f"/apps/{app['id']}/dingtalk/create-app/{data['session_id']}"
    )
    assert success.status_code == 200, success.text
    payload = success.json()
    assert payload["status"] == "success"
    assert payload["client_id"] == "cli_ding"
    assert payload["client_secret"] == "sec_ding"


def test_feishu_scan_creates_and_returns_credentials(
    alice_env, fake_redis, fake_feishu
):
    client = alice_env.client
    app = _make_app(client, name="飞书扫码创建")

    created = client.post(f"/apps/{app['id']}/feishu/create-app")
    assert created.status_code == 200, created.text
    data = created.json()
    assert "from=sdk" in data["qr_url"]
    assert "source=python-sdk%2Fenjiu-mind" in data["qr_url"] or (
        "source=python-sdk/enjiu-mind" in data["qr_url"]
    )

    pending = client.get(
        f"/apps/{app['id']}/feishu/create-app/{data['session_id']}"
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "waiting"

    success = client.get(
        f"/apps/{app['id']}/feishu/create-app/{data['session_id']}"
    )
    assert success.status_code == 200, success.text
    payload = success.json()
    assert payload["status"] == "success"
    assert payload["client_id"] == "cli_feishu"
    assert payload["client_secret"] == "sec_feishu"


def test_scan_cancel_and_scope(alice_env, fake_redis, fake_dingtalk):
    client = alice_env.client
    app = _make_app(client, name="扫码取消")
    created = client.post(f"/apps/{app['id']}/dingtalk/create-app").json()

    cancelled = client.delete(
        f"/apps/{app['id']}/dingtalk/create-app/{created['session_id']}"
    )
    assert cancelled.status_code == 200, cancelled.text
    missing = client.get(
        f"/apps/{app['id']}/dingtalk/create-app/{created['session_id']}"
    )
    assert missing.status_code == 404

    async def _scope_check():
        data = await service.create_dingtalk_session(
            tenant_id=1, app_id=1, user_id=1
        )
        return await service.poll_session(
            tenant_id=1,
            app_id=1,
            user_id=2,
            platform=service.PLATFORM_DINGTALK,
            session_id=data["session_id"],
        )

    assert asyncio.run(_scope_check()) is None


def test_scan_degrades_when_redis_unavailable(alice_env, monkeypatch):
    class BrokenRedis(FakeRedis):
        async def ping(self):
            raise RuntimeError("redis down")

    monkeypatch.setattr(service, "_redis_client", lambda: BrokenRedis({}))
    client = alice_env.client
    app = _make_app(client, name="扫码降级")

    res = client.post(f"/apps/{app['id']}/dingtalk/create-app")
    assert res.status_code == 503
    assert "手动填写" in res.json()["detail"]
