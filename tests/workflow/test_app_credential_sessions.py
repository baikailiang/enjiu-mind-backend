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

    async def fake_post_form(url, body, **kwargs):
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
    pending_payload = pending.json()
    assert pending_payload["status"] == "waiting"
    # 平台建议 1 秒，服务端下限是 2 秒；这个值要透给前端调整轮询节奏
    assert pending_payload["interval"] == 2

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


# ── 飞书 poll 用 HTTP 400 表达「还没扫码」──────────────────────────────────

class _FakeResponse:
    def __init__(self, status_code: int, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.content = b"x" if payload is not None or text else b""

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeAsyncClient:
    def __init__(self, response: _FakeResponse):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, data=None, json=None):
        return self._response


def _patch_http(monkeypatch, response: _FakeResponse):
    monkeypatch.setattr(
        service.httpx, "AsyncClient", lambda *args, **kwargs: _FakeAsyncClient(response)
    )


def test_post_form_surfaces_platform_error_detail(monkeypatch):
    _patch_http(
        monkeypatch,
        _FakeResponse(
            400,
            {"error": "invalid_grant", "error_description": "device_code is invalid"},
        ),
    )
    with pytest.raises(service.CredentialRegistrationError) as exc:
        asyncio.run(service._post_form("https://example.invalid", {"action": "poll"}))
    message = str(exc.value)
    assert "HTTP 400" in message
    assert "device_code is invalid" in message


def test_post_form_reports_status_for_non_json_error(monkeypatch):
    _patch_http(monkeypatch, _FakeResponse(502, None, text="Bad Gateway"))
    with pytest.raises(service.CredentialRegistrationError) as exc:
        asyncio.run(service._post_form("https://example.invalid", {"action": "init"}))
    message = str(exc.value)
    # 以前这里会变成「返回了无法识别的内容」，状态码丢了
    assert "HTTP 502" in message
    assert "Bad Gateway" in message


def test_post_form_can_hand_4xx_body_to_caller(monkeypatch):
    _patch_http(
        monkeypatch, _FakeResponse(400, {"error": "authorization_pending", "code": 20094})
    )
    payload = asyncio.run(
        service._post_form(
            "https://example.invalid", {"action": "poll"}, allow_http_error=True
        )
    )
    assert payload["error"] == "authorization_pending"


def test_poll_feishu_treats_pending_400_as_waiting(monkeypatch):
    """飞书把 authorization_pending 放在 HTTP 400 里，必须当作「继续等待」。"""
    _patch_http(
        monkeypatch, _FakeResponse(400, {"error": "authorization_pending", "code": 20094})
    )
    result = asyncio.run(
        service._poll_feishu(
            {"device_code": "device-x", "domain": "https://example.invalid", "interval": 5}
        )
    )
    assert result == {"status": "waiting", "interval": 5}


def test_poll_feishu_reports_invalid_grant(monkeypatch):
    _patch_http(
        monkeypatch,
        _FakeResponse(
            400,
            {
                "error": "invalid_grant",
                "error_description": "The device_code is invalid. Please restart the device authorization flow.",
            },
        ),
    )
    result = asyncio.run(
        service._poll_feishu(
            {"device_code": "device-x", "domain": "https://example.invalid", "interval": 5}
        )
    )
    assert result["status"] == "error"
    assert "device_code is invalid" in result["error"]


def test_poll_feishu_slow_down_extends_interval(monkeypatch):
    _patch_http(monkeypatch, _FakeResponse(400, {"error": "slow_down"}))
    result = asyncio.run(
        service._poll_feishu(
            {"device_code": "device-x", "domain": "https://example.invalid", "interval": 5}
        )
    )
    assert result == {"status": "waiting", "interval": 10}


# ── 企业微信智能机器人：扫码创建 ─────────────────────────────────────────

@pytest.fixture
def fake_wecom(monkeypatch):
    queries = iter(
        [
            {"data": {"status": "waiting"}},
            {
                "data": {
                    "status": "success",
                    "bot_info": {"botid": "bot-wecom", "secret": "sec-wecom"},
                }
            },
        ]
    )

    async def fake_get_json(url, params=None):
        if "generate" in url:
            return {
                "data": {
                    "scode": "scode-1",
                    "auth_url": "https://work.weixin.qq.com/ai/qc/c?s=scode-1",
                }
            }
        if "query_result" in url:
            return next(queries)
        raise AssertionError(url)

    monkeypatch.setattr(service, "_get_json", fake_get_json)


def test_wecom_scan_creates_and_returns_credentials(
    alice_env, fake_redis, fake_wecom
):
    client = alice_env.client
    app = _make_app(client, name="企微扫码创建")

    created = client.post(f"/apps/{app['id']}/wecom_bot/create-app")
    assert created.status_code == 200, created.text
    data = created.json()
    assert data["qr_url"].startswith("https://work.weixin.qq.com/ai/qc/c")
    assert data["session_id"]

    pending = client.get(
        f"/apps/{app['id']}/wecom_bot/create-app/{data['session_id']}"
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["status"] == "waiting"

    success = client.get(
        f"/apps/{app['id']}/wecom_bot/create-app/{data['session_id']}"
    )
    assert success.status_code == 200, success.text
    payload = success.json()
    assert payload["status"] == "success"
    # 契约与钉钉/飞书一致：前端拿到 client_id/client_secret 回填成 Bot ID / Secret
    assert payload["client_id"] == "bot-wecom"
    assert payload["client_secret"] == "sec-wecom"


def test_wecom_scan_reports_incomplete_bot_info(alice_env, fake_redis, monkeypatch):
    async def fake_get_json(url, params=None):
        if "generate" in url:
            return {
                "data": {
                    "scode": "scode-2",
                    "auth_url": "https://work.weixin.qq.com/ai/qc/c?s=scode-2",
                }
            }
        return {"data": {"status": "success", "bot_info": {}}}

    monkeypatch.setattr(service, "_get_json", fake_get_json)
    client = alice_env.client
    app = _make_app(client, name="企微扫码不完整")
    created = client.post(f"/apps/{app['id']}/wecom_bot/create-app").json()
    result = client.get(
        f"/apps/{app['id']}/wecom_bot/create-app/{created['session_id']}"
    ).json()
    assert result["status"] == "error"
    assert "凭据" in result["error"]
