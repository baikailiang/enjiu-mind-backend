"""通用渠道基座：配置 CRUD、回调验签、幂等、运行与回复。

P0 阶段没有任何真实平台适配器，用例里注册一个假适配器来钉住整个骨架：
只要这组用例通过，"平台回调 → 去重 → 跑工作流 → 回复" 这条链路就是通的，
后续接企业微信 / 公众号只需要写适配器，不用再动业务层。
"""
from __future__ import annotations

import pytest

from app.channels.generic import registry
from app.channels.generic.base import BaseChannelAdapter, ChannelCapabilities, InboundMessage
from app.services import app_channel_service as channel_service
from tests.workflow.test_workflow_apps import _graph, _publish

SENT: list[tuple[int, str, str]] = []


class _FakeAdapter(BaseChannelAdapter):
    channel_type = "fake_channel"
    display_name = "测试渠道"
    capabilities = ChannelCapabilities(
        inbound_image=True, inbound_document=True, reply_markdown=True
    )

    def validate_config(self, config: dict) -> dict:
        if not str(config.get("app_secret") or ""):
            raise ValueError("缺少 app_secret")
        return {"app_id": config.get("app_id", ""), "app_secret": config["app_secret"]}

    async def parse_inbound(self, channel, request):
        payload = await request.json()
        if payload.get("ignore"):
            return None
        return [
            InboundMessage(
                external_message_id=str(payload.get("message_id", "")),
                conversation_key=str(payload.get("conversation", "conv-1")),
                sender_id=str(payload.get("sender", "user-1")),
                text=str(payload.get("text", "")),
            )
        ]

    async def send_reply(self, channel, message, text: str) -> None:
        SENT.append((int(channel.id), message.external_message_id, text))


@pytest.fixture
def fake_adapter():
    registry.register_adapter(_FakeAdapter(), replace=True)
    SENT.clear()
    try:
        yield _FakeAdapter
    finally:
        registry.unregister_adapter(_FakeAdapter.channel_type)
        SENT.clear()


def _make_app(client, name: str = "渠道应用") -> dict:
    wf = client.post("/workflows", json={"name": name, "graph_dsl": _graph()}).json()
    _publish(client, wf["id"])
    return client.post("/apps", json={"workflow_id": wf["id"]}).json()


def _create_channel(client, app_id: int, **overrides) -> dict:
    payload = {
        "channel_type": "fake_channel",
        "display_name": "渠道A",
        "config": {"app_id": "wx-app-1", "app_secret": "topsecret1234"},
        "input_field": "q",
    }
    payload.update(overrides)
    res = client.post(f"/apps/{app_id}/generic-channels", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def test_create_channel_masks_secrets_and_exposes_callback(
    alice_env, fake_adapter
) -> None:
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    assert channel["channel_type"] == "fake_channel"
    assert channel["channel_label"] == "测试渠道"
    assert channel["config_masked"]["app_secret"] == "****1234"
    assert channel["config_masked"]["app_id"] == "wx-app-1"
    assert channel["callback_path"] == (
        f"/api/v1/channels/fake_channel/{channel['id']}/callback"
    )
    assert channel["status"] == "pending"
    # 密文落库，明文不出现在返回体里
    assert "topsecret1234" not in str(channel)


def test_create_channel_rejects_unknown_type_and_bad_config(
    alice_env, fake_adapter
) -> None:
    client = alice_env.client
    app = _make_app(client)

    unknown = client.post(
        f"/apps/{app['id']}/generic-channels",
        json={
            "channel_type": "not_installed",
            "display_name": "未知",
            "config": {},
        },
    )
    assert unknown.status_code == 400, unknown.text

    bad = client.post(
        f"/apps/{app['id']}/generic-channels",
        json={
            "channel_type": "fake_channel",
            "display_name": "缺密钥",
            "config": {"app_id": "x"},
        },
    )
    assert bad.status_code == 400, bad.text
    assert "app_secret" in bad.text


def test_channel_name_is_unique_per_app(alice_env, fake_adapter) -> None:
    client = alice_env.client
    app = _make_app(client)
    _create_channel(client, app["id"], display_name="重复名")
    again = client.post(
        f"/apps/{app['id']}/generic-channels",
        json={
            "channel_type": "fake_channel",
            "display_name": "重复名",
            "config": {"app_secret": "another-secret"},
        },
    )
    assert again.status_code == 409, again.text


def test_callback_runs_workflow_and_replies(alice_env, fake_adapter, monkeypatch) -> None:
    mp = monkeypatch
    mp.setattr(channel_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    res = client.post(
        f"/channels/fake_channel/{channel['id']}/callback",
        json={"message_id": "m-1", "text": "你好", "conversation": "c-1", "sender": "u-1"},
    )
    assert res.status_code == 200, res.text
    assert res.text == "success"

    assert SENT == [(channel["id"], "m-1", "你好")]

    messages = client.get(
        f"/apps/generic-channels/{channel['id']}/messages"
    ).json()
    assert len(messages) == 1
    assert messages[0]["status"] == "replied"
    assert messages[0]["reply_text"] == "你好"
    assert messages[0]["run_id"] is not None
    assert messages[0]["message_type"] == "text"

    # 收到回调后渠道状态从 pending 变成 connected
    listed = client.get(f"/apps/{app['id']}/generic-channels").json()
    assert listed[0]["status"] == "connected"


def test_duplicate_message_is_ignored(alice_env, fake_adapter, monkeypatch) -> None:
    monkeypatch.setattr(channel_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    url = f"/channels/fake_channel/{channel['id']}/callback"
    payload = {"message_id": "m-dup", "text": "只跑一次"}
    assert client.post(url, json=payload).text == "success"
    assert client.post(url, json=payload).text == "success"

    assert len(SENT) == 1
    messages = client.get(f"/apps/generic-channels/{channel['id']}/messages").json()
    assert len(messages) == 1


def test_disabled_channel_acks_without_running(alice_env, fake_adapter, monkeypatch) -> None:
    monkeypatch.setattr(channel_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    patched = client.patch(
        f"/apps/generic-channels/{channel['id']}", json={"is_enabled": False}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["status"] == "disabled"

    res = client.post(
        f"/channels/fake_channel/{channel['id']}/callback",
        json={"message_id": "m-off", "text": "在吗"},
    )
    assert res.status_code == 200
    assert SENT == []


def test_non_message_callback_is_acked(alice_env, fake_adapter) -> None:
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    res = client.post(
        f"/channels/fake_channel/{channel['id']}/callback",
        json={"ignore": True},
    )
    assert res.status_code == 200
    assert SENT == []


def test_callback_rejects_mismatched_type_and_unknown_channel(
    alice_env, fake_adapter
) -> None:
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    wrong_type = client.post(
        f"/channels/other_type/{channel['id']}/callback",
        json={"message_id": "x"},
    )
    assert wrong_type.status_code == 404

    missing = client.post(
        "/channels/fake_channel/999999/callback", json={"message_id": "x"}
    )
    assert missing.status_code == 404


def test_update_config_rotates_fingerprint_and_resets_status(
    alice_env, fake_adapter, monkeypatch
) -> None:
    monkeypatch.setattr(channel_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    # 先收一条消息，让状态变成 connected
    client.post(
        f"/channels/fake_channel/{channel['id']}/callback",
        json={"message_id": "m-1", "text": "你好"},
    )
    assert client.get(f"/apps/{app['id']}/generic-channels").json()[0]["status"] == "connected"

    updated = client.patch(
        f"/apps/generic-channels/{channel['id']}",
        json={"config": {"app_id": "wx-app-2", "app_secret": "newsecret9999"}},
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["config_masked"]["app_secret"] == "****9999"
    # 凭据变更后需要重建连接 / 重新验证
    assert body["status"] == "pending"


def test_message_requires_external_id(alice_env, fake_adapter, monkeypatch) -> None:
    monkeypatch.setattr(channel_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    app = _make_app(client)
    channel = _create_channel(client, app["id"])

    res = client.post(
        f"/channels/fake_channel/{channel['id']}/callback",
        json={"text": "没有消息 ID"},
    )
    assert res.status_code == 400, res.text


def test_overview_includes_wecom_card(alice_env):
    """「接入渠道」总览里出现企业微信卡片。"""
    client = alice_env.client
    app = _make_app(client, name="总览卡片")
    channel = client.post(
        f"/apps/{app['id']}/generic-channels",
        json={
            "channel_type": "wecom_bot",
            "display_name": "企业微信",
            "config": {"bot_id": "b1", "secret": "s1"},
            "input_field": "q",
        },
    )
    assert channel.status_code == 201, channel.text

    overview = client.get(f"/apps/{app['id']}/channels").json()
    wecom = next(item for item in overview if item["key"] == "wecom_bot")
    assert wecom["name"] == "企业微信"
    assert wecom["enabled"] is True
    # 未启动 worker，状态是等待通道进程
    assert wecom["status"] == "pending"
    assert wecom["detail"] == "等待通道进程"
