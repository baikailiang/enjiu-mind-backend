"""企业微信机器人（AI Bot）接入。

覆盖三块：
1. 协议帧构造（订阅 / 回复 / 流式快照）；
2. 入站帧解析（消息 → InboundMessage）；
3. 把连接体接到通用渠道业务层，端到端跑一次工作流。

真实联调需要企业微信后台的 bot_id / secret，这里用假 WS 记录发出的帧来断言协议。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.channels.generic import get_adapter
from app.channels.generic.adapters.wecom_bot import WeComBotConnector
from app.channels.generic.base import BaseChannelAdapter, InboundMessage
from app.core.workflow_engine import WorkflowEvent
from app.services import app_channel_service as channel_service
from tests.workflow.test_workflow_apps import _graph, _publish


class _FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.frames.append(json.loads(data))


class _RecordingAdapter(BaseChannelAdapter):
    channel_type = "recording"
    display_name = "记录用"

    def __init__(self) -> None:
        self.updates: list[tuple[str, bool]] = []

    async def send_stream_update(self, channel, message, text, *, finished):
        self.updates.append((text, finished))

    async def send_reply(self, channel, message, text):
        self.updates.append((text, True))


class _FakeHandle:
    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.finished = asyncio.Event()
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


async def _noop(*args, **kwargs):
    return None


@pytest.fixture(autouse=True)
def _clear_connections():
    """适配器是进程内单例，用例之间要把假连接摘掉，避免串号。"""
    yield
    get_adapter("wecom_bot")._connectors.clear()


def _channel(channel_id: int = 1):
    return SimpleNamespace(id=channel_id, channel_type="wecom_bot")


def _inbound(**raw) -> InboundMessage:
    return InboundMessage(
        external_message_id="m-1",
        conversation_key="c-1",
        sender_id="u-1",
        text="你好",
        raw=raw or {"req_id": "req-1", "stream_id": "st-1"},
    )


def _connected(adapter, channel_id: int = 1):
    channel = _channel(channel_id)
    connector = adapter.create_connector(
        channel, {"bot_id": "b", "secret": "s"}, on_message=_noop, on_status=_noop
    )
    ws = _FakeWS()
    connector._ws = ws
    connector._ready = True
    return channel, connector, ws


# ── 配置与能力 ────────────────────────────────────────────────
def test_adapter_validates_config() -> None:
    adapter = get_adapter("wecom_bot")
    with pytest.raises(ValueError):
        adapter.validate_config({})
    with pytest.raises(ValueError):
        adapter.validate_config({"bot_id": "b"})
    with pytest.raises(ValueError):
        adapter.validate_config({"bot_id": "b", "secret": "s", "ws_url": "http://x"})
    normalized = adapter.validate_config({"bot_id": "b", "secret": "s"})
    assert normalized["ws_url"].startswith("wss://")


def test_capabilities_declare_long_connection() -> None:
    caps = get_adapter("wecom_bot").capabilities
    assert caps.webhook is False
    assert caps.streaming is True
    assert caps.group_chat is True
    # P1 不做媒体：面板据此隐藏图片/文件映射
    assert caps.inbound_image is False
    assert caps.inbound_document is False


# ── 出站帧 ────────────────────────────────────────────────────
def test_on_inbound_sends_placeholder_frame() -> None:
    adapter = get_adapter("wecom_bot")
    channel, _, ws = _connected(adapter)
    asyncio.run(adapter.on_inbound(channel, _inbound()))

    frame = ws.frames[-1]
    assert frame["cmd"] == "aibot_respond_msg"
    assert frame["headers"]["req_id"] == "req-1"
    assert frame["body"]["msgtype"] == "stream"
    assert frame["body"]["stream"] == {"id": "st-1", "finish": False, "content": ""}


def test_stream_updates_and_final_frame() -> None:
    adapter = get_adapter("wecom_bot")
    channel, _, ws = _connected(adapter)
    message = _inbound()

    asyncio.run(adapter.send_stream_update(channel, message, "你", finished=False))
    asyncio.run(adapter.send_stream_update(channel, message, "你好", finished=False))
    asyncio.run(adapter.send_reply(channel, message, "你好，世界"))

    streams = [frame["body"]["stream"] for frame in ws.frames]
    assert streams[0] == {"id": "st-1", "finish": False, "content": "你"}
    assert streams[1] == {"id": "st-1", "finish": False, "content": "你好"}
    assert streams[2] == {"id": "st-1", "finish": True, "content": "你好，世界"}


def test_send_without_connection_raises() -> None:
    adapter = get_adapter("wecom_bot")
    channel = _channel(999)
    with pytest.raises(RuntimeError):
        asyncio.run(adapter.send_reply(channel, _inbound(), "x"))


# ── 入站解析 ──────────────────────────────────────────────────
def _callback_frame(**body) -> dict:
    return {"cmd": "aibot_msg_callback", "headers": {"req_id": "req-9"}, "body": body}


def test_parse_group_text_message() -> None:
    captured = []

    async def on_message(channel_id, inbound):
        captured.append((channel_id, inbound))

    connector = WeComBotConnector(
        channel_id=7, bot_id="b", secret="s", on_message=on_message, on_status=_noop
    )
    frame = _callback_frame(
        msgid="m-9",
        msgtype="text",
        chattype="group",
        chatid="chat-1",
        text={"content": "你好"},
        **{"from": {"userid": "u-1", "alias": "张三"}},
    )
    asyncio.run(connector._handle_message(frame, "req-9"))

    channel_id, inbound = captured[0]
    assert channel_id == 7
    assert inbound.external_message_id == "m-9"
    assert inbound.text == "你好"
    assert inbound.sender_id == "u-1"
    assert inbound.sender_name == "张三"
    # 群聊：会话键 = chatid + 发送者，群内按人独立记忆
    assert inbound.conversation_key == "chat-1\u0000u-1"
    assert inbound.raw["req_id"] == "req-9"
    assert inbound.raw["stream_id"].startswith("stream_")


def test_parse_single_markdown_message() -> None:
    captured = []

    async def on_message(channel_id, inbound):
        captured.append(inbound)

    connector = WeComBotConnector(
        channel_id=1, bot_id="b", secret="s", on_message=on_message, on_status=_noop
    )
    frame = _callback_frame(
        msgid="m-10",
        msgtype="markdown",
        chattype="single",
        markdown={"content": "**加粗**"},
        **{"from": {"userid": "u-2"}},
    )
    asyncio.run(connector._handle_message(frame, "req-10"))

    assert captured[0].text == "**加粗**"
    # 单聊：会话键就是发送者
    assert captured[0].conversation_key == "u-2"


def test_unsupported_msgtype_is_ignored() -> None:
    captured = []

    async def on_message(channel_id, inbound):
        captured.append(inbound)

    connector = WeComBotConnector(
        channel_id=1, bot_id="b", secret="s", on_message=on_message, on_status=_noop
    )
    asyncio.run(
        connector._handle_message(
            _callback_frame(msgid="m-11", msgtype="image", image={"url": "x"}), "req-11"
        )
    )
    assert captured == []


# ── 流式消费 ──────────────────────────────────────────────────
def test_consume_stream_sends_cumulative_snapshots() -> None:
    adapter = _RecordingAdapter()
    handle = _FakeHandle()
    plan = SimpleNamespace(stream_node_id="llm_1")

    async def scenario():
        await handle.queue.put(WorkflowEvent("answer", {"node_id": "llm_1", "chunk": "你"}))
        # 非目标节点的增量必须被过滤掉
        await handle.queue.put(WorkflowEvent("answer", {"node_id": "other", "chunk": "X"}))
        await handle.queue.put(WorkflowEvent("answer", {"node_id": "llm_1", "chunk": "好"}))
        handle.finished.set()
        await handle.queue.put(WorkflowEvent("workflow.completed", {}))
        return await channel_service._consume_stream(
            adapter, _channel(), _inbound(), handle, plan, timeout=5
        )

    buffer, timed_out = asyncio.run(scenario())

    assert buffer == "你好"
    assert timed_out is False
    # 每帧都是全量快照，不是增量
    assert adapter.updates == [("你", False), ("你好", False)]


def test_consume_stream_auto_selects_executed_candidate() -> None:
    adapter = _RecordingAdapter()
    handle = _FakeHandle()
    plan = SimpleNamespace(
        stream_node_id=None,
        stream_candidates=[
            {"id": "llm_1", "title": "分支一"},
            {"id": "llm_2", "title": "分支二"},
        ],
    )

    async def scenario():
        await handle.queue.put(WorkflowEvent("answer", {"node_id": "other", "chunk": "忽略"}))
        await handle.queue.put(WorkflowEvent("answer", {"node_id": "llm_2", "chunk": "你"}))
        await handle.queue.put(WorkflowEvent("answer", {"node_id": "llm_1", "chunk": "忽略"}))
        await handle.queue.put(WorkflowEvent("answer", {"node_id": "llm_2", "chunk": "好"}))
        handle.finished.set()
        await handle.queue.put(WorkflowEvent("workflow.completed", {}))
        return await channel_service._consume_stream(
            adapter, _channel(), _inbound(), handle, plan, timeout=5
        )

    buffer, timed_out = asyncio.run(scenario())

    assert buffer == "你好"
    assert timed_out is False
    assert adapter.updates == [("你", False), ("你好", False)]


def test_consume_stream_timeout_stops_run() -> None:
    adapter = _RecordingAdapter()
    handle = _FakeHandle()

    async def scenario():
        return await channel_service._consume_stream(
            adapter, _channel(), _inbound(), handle, SimpleNamespace(stream_node_id=None), timeout=1
        )

    buffer, timed_out = asyncio.run(scenario())
    assert buffer == ""
    assert timed_out is True
    assert handle.stopped is True


# ── 端到端 ────────────────────────────────────────────────────
def test_connection_message_runs_workflow_and_replies(
    alice_env, monkeypatch
) -> None:
    monkeypatch.setattr(channel_service, "SessionLocal", alice_env.session_factory)
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "企微渠道应用", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])
    app = client.post("/apps", json={"workflow_id": wf["id"]}).json()

    created = client.post(
        f"/apps/{app['id']}/generic-channels",
        json={
            "channel_type": "wecom_bot",
            "display_name": "企微机器人",
            "config": {"bot_id": "bot-1", "secret": "s1"},
            "input_field": "q",
        },
    )
    assert created.status_code == 201, created.text
    channel = created.json()
    # 长连接型渠道没有 HTTP 回调地址
    assert channel["callback_path"] is None
    assert channel["config_masked"]["secret"] == "****"

    adapter = get_adapter("wecom_bot")
    _, _, ws = _connected(adapter, channel["id"])
    inbound = _inbound(req_id="req-e2e", stream_id="st-e2e")
    asyncio.run(channel_service.handle_connection_message(channel["id"], inbound))

    # 第一帧是占位，最后一帧是最终结果
    assert ws.frames[0]["body"]["stream"]["content"] == ""
    final = ws.frames[-1]["body"]["stream"]
    assert final["finish"] is True
    assert final["content"] == "你好"

    messages = client.get(
        f"/apps/generic-channels/{channel['id']}/messages"
    ).json()
    assert len(messages) == 1
    assert messages[0]["status"] == "replied"
    assert messages[0]["reply_text"] == "你好"


def test_wecom_channel_rejects_http_callback(alice_env) -> None:
    client = alice_env.client
    wf = client.post(
        "/workflows", json={"name": "企微回调拒绝", "graph_dsl": _graph()}
    ).json()
    _publish(client, wf["id"])
    app = client.post("/apps", json={"workflow_id": wf["id"]}).json()
    channel = client.post(
        f"/apps/{app['id']}/generic-channels",
        json={
            "channel_type": "wecom_bot",
            "display_name": "企微机器人2",
            "config": {"bot_id": "bot-2", "secret": "s2"},
            "input_field": "q",
        },
    ).json()

    res = client.post(
        f"/channels/wecom_bot/{channel['id']}/callback", json={"msgid": "x"}
    )
    assert res.status_code == 404
