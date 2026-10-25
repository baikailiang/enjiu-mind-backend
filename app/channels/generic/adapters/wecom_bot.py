"""企业微信「智能机器人（AI Bot）」接入。

接入形态：**WebSocket 长连接**，不需要公网回调，与钉钉 / 飞书一致。

协议要点（腾讯开放文档 path/101463，与 LangBot 的实现对齐）：

    wss://openws.work.weixin.qq.com

    订阅   {"cmd":"aibot_subscribe","headers":{"req_id":...},"body":{"bot_id","secret"}}
    心跳   {"cmd":"ping","headers":{"req_id":"ping_..."}}
    收消息 {"cmd":"aibot_msg_callback","headers":{"req_id"},"body":{...}}
    回复   {"cmd":"aibot_respond_msg","headers":{"req_id":"<原样带回>"},
            "body":{"msgtype":"stream","stream":{"id":"<stream_id>","finish":bool,"content":"..."}}}

两个容易踩的点：

1. 回复必须带**收到的那个 req_id**，不能自己造；
2. `stream.content` 是**全量快照**而不是增量——同一个 stream.id 每发一帧都会
   覆盖显示，所以这里是「累积后整段发送」，不是把 delta 直接丢过去。

P1 只处理文本入站（text / markdown）。图片、文件、语音需要额外走
`aibot_upload_media_*` 三段式上传与 AES 解密下载，等有真实凭据可联调时再做，
因此 `capabilities` 里 image/document 明确声明为 False，面板不会给它们开映射项。
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from typing import Any, Callable, Optional

from websockets.asyncio.client import connect

from app.channels.generic.base import (
    BaseChannelAdapter,
    ChannelCapabilities,
    InboundMessage,
)

log = logging.getLogger(__name__)

DEFAULT_WS_URL = "wss://openws.work.weixin.qq.com"

CMD_SUBSCRIBE = "aibot_subscribe"
CMD_HEARTBEAT = "ping"
CMD_MSG_CALLBACK = "aibot_msg_callback"
CMD_EVENT_CALLBACK = "aibot_event_callback"
CMD_RESPOND_MSG = "aibot_respond_msg"

_AUTH_TIMEOUT_SECONDS = 15.0
_HEARTBEAT_SECONDS = 30.0
#: 连续这么久没有任何 pong 就主动断开重连（微信侧异常时 socket 可能已死但没报错）。
_PONG_STALE_SECONDS = 90.0
_RECONNECT_MAX_DELAY = 30.0
_MAX_INFLIGHT = 50
_MAX_FRAME_BYTES = 2 * 1024 * 1024


def _req_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{secrets.token_hex(4)}"


class WeComBotConnector:
    """一条企业微信机器人的长连接。

    `run()` 会一直重连直到 `stop()`；上层（worker）负责按配置变更重建它。
    """

    def __init__(
        self,
        *,
        channel_id: int,
        bot_id: str,
        secret: str,
        on_message: Callable[[int, InboundMessage], Any],
        on_status: Callable[[int, str, Optional[str]], Any],
        ws_url: str = DEFAULT_WS_URL,
    ) -> None:
        self.channel_id = int(channel_id)
        self.bot_id = bot_id
        self.secret = secret
        self.ws_url = ws_url or DEFAULT_WS_URL
        self._on_message = on_message
        self._on_status = on_status

        self._ws = None
        self._running = False
        self._ready = False
        self._last_pong = 0.0
        self._tasks: set[asyncio.Task] = set()

    # ── 生命周期 ────────────────────────────────────────────
    async def run(self) -> None:
        self._running = True
        attempt = 0
        while self._running:
            try:
                await self._connect_once()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 任何连接异常都走重连
                log.warning("企业微信渠道 #%s 连接中断：%s", self.channel_id, exc)
                await self._notify_status("error", str(exc) or "连接中断")
            if not self._running:
                break
            attempt += 1
            delay = min(2 ** (attempt - 1), _RECONNECT_MAX_DELAY)
            log.info("企业微信渠道 #%s 将在 %.0fs 后重连（第 %s 次）", self.channel_id, delay, attempt)
            await asyncio.sleep(delay)

    async def stop(self) -> None:
        self._running = False
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
        for task in tuple(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()

    async def _connect_once(self) -> None:
        async with connect(
            self.ws_url,
            open_timeout=_AUTH_TIMEOUT_SECONDS,
            ping_interval=None,
            max_size=_MAX_FRAME_BYTES,
        ) as ws:
            self._ws = ws
            self._ready = False
            await self._send(ws, self._subscribe_frame())
            if not await self._wait_auth(ws):
                raise RuntimeError("企业微信机器人订阅失败，请检查 bot_id / secret")
            self._ready = True
            self._last_pong = time.monotonic()
            await self._notify_status("connected", None)
            log.info("企业微信渠道 #%s 已连接", self.channel_id)

            heartbeat = asyncio.create_task(self._heartbeat_loop(ws))
            try:
                async for raw in ws:
                    await self._handle_raw(ws, raw)
            finally:
                heartbeat.cancel()
                self._ready = False
                self._ws = None

    def _subscribe_frame(self) -> dict[str, Any]:
        return {
            "cmd": CMD_SUBSCRIBE,
            "headers": {"req_id": _req_id(CMD_SUBSCRIBE)},
            "body": {"bot_id": self.bot_id, "secret": self.secret},
        }

    async def _wait_auth(self, ws) -> bool:
        deadline = time.monotonic() + _AUTH_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(
                    ws.recv(), timeout=max(0.1, deadline - time.monotonic())
                )
            except asyncio.TimeoutError:
                return False
            frame = _decode(raw)
            if frame is None:
                continue
            req_id = str((frame.get("headers") or {}).get("req_id") or "")
            if not req_id.startswith(CMD_SUBSCRIBE):
                continue
            if int(frame.get("errcode", -1)) == 0:
                return True
            log.error(
                "企业微信渠道 #%s 订阅失败：errcode=%s errmsg=%s",
                self.channel_id,
                frame.get("errcode"),
                frame.get("errmsg"),
            )
            return False
        return False

    async def _heartbeat_loop(self, ws) -> None:
        try:
            while self._running and not getattr(ws, "closed", False):
                await asyncio.sleep(_HEARTBEAT_SECONDS)
                if time.monotonic() - self._last_pong > _PONG_STALE_SECONDS:
                    log.warning(
                        "企业微信渠道 #%s 心跳超时 %.0fs，主动重连",
                        self.channel_id,
                        time.monotonic() - self._last_pong,
                    )
                    await ws.close()
                    return
                await self._send(
                    ws,
                    {"cmd": CMD_HEARTBEAT, "headers": {"req_id": _req_id(CMD_HEARTBEAT)}},
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 发送失败交给外层重连
            log.warning("企业微信渠道 #%s 心跳发送失败：%s", self.channel_id, exc)

    # ── 收帧 ────────────────────────────────────────────────
    async def _handle_raw(self, ws, raw) -> None:
        frame = _decode(raw)
        if frame is None:
            return
        cmd = str(frame.get("cmd") or "")
        req_id = str((frame.get("headers") or {}).get("req_id") or "")

        if cmd == CMD_MSG_CALLBACK:
            self._spawn(self._handle_message(frame, req_id))
            return
        if cmd == CMD_EVENT_CALLBACK:
            # 进入会话、卡片回调等事件 P1 不处理，仅记录。
            log.debug("企业微信渠道 #%s 收到事件回调，已忽略", self.channel_id)
            return
        if req_id.startswith(CMD_HEARTBEAT):
            if int(frame.get("errcode", -1)) == 0:
                self._last_pong = time.monotonic()
            return

    def _spawn(self, coro) -> None:
        for task in tuple(self._tasks):
            if task.done():
                self._tasks.discard(task)
        if len(self._tasks) >= _MAX_INFLIGHT:
            coro.close()
            log.warning("企业微信渠道 #%s 并发已满，丢弃本次消息", self.channel_id)
            return
        task = asyncio.create_task(coro)
        self._tasks.add(task)

        def _done(done: asyncio.Task) -> None:
            self._tasks.discard(done)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(_done)

    async def _handle_message(self, frame: dict[str, Any], req_id: str) -> None:
        body = frame.get("body") if isinstance(frame.get("body"), dict) else {}
        msgtype = str(body.get("msgtype") or "")
        text = ""
        if msgtype == "text":
            text = str((body.get("text") or {}).get("content") or "")
        elif msgtype == "markdown":
            text = str((body.get("markdown") or {}).get("content") or "")
        else:
            log.info(
                "企业微信渠道 #%s 收到暂不支持的 msgtype=%s，已忽略",
                self.channel_id,
                msgtype or "(空)",
            )
            return

        sender = body.get("from") if isinstance(body.get("from"), dict) else {}
        user_id = str(sender.get("userid") or "")
        chat_id = str(body.get("chatid") or "")
        msg_id = str(body.get("msgid") or req_id)
        conversation_key = f"{chat_id}\0{user_id}" if chat_id else user_id

        inbound = InboundMessage(
            external_message_id=msg_id,
            conversation_key=conversation_key,
            sender_id=user_id,
            sender_name=str(sender.get("alias") or sender.get("name") or user_id),
            text=text,
            raw={
                "req_id": req_id,
                "stream_id": _req_id("stream"),
                "chat_type": str(body.get("chattype") or "single"),
            },
        )
        await self._on_message(self.channel_id, inbound)

    # ── 发送 ────────────────────────────────────────────────
    async def push_stream(
        self, message: InboundMessage, content: str, *, finished: bool
    ) -> None:
        """下发一帧流式内容。`content` 必须是全量快照。"""
        ws = self._ws
        if ws is None or not self._ready:
            raise RuntimeError("企业微信渠道未连接")
        raw = message.raw or {}
        req_id = str(raw.get("req_id") or "")
        stream_id = str(raw.get("stream_id") or "")
        if not req_id or not stream_id:
            raise RuntimeError("企业微信回复缺少 req_id / stream_id")
        await self._send(
            ws,
            {
                "cmd": CMD_RESPOND_MSG,
                "headers": {"req_id": req_id},
                "body": {
                    "msgtype": "stream",
                    "stream": {
                        "id": stream_id,
                        "finish": bool(finished),
                        "content": content,
                    },
                },
            },
        )

    async def _send(self, ws, frame: dict[str, Any]) -> None:
        await ws.send(json.dumps(frame, ensure_ascii=False))

    async def _notify_status(self, status: str, error: Optional[str]) -> None:
        try:
            await self._on_status(self.channel_id, status, error)
        except Exception:  # noqa: BLE001 - 状态回写失败不能影响连接
            log.exception("企业微信渠道 #%s 状态回写失败", self.channel_id)


class WeComBotAdapter(BaseChannelAdapter):
    channel_type = "wecom_bot"
    display_name = "企业微信"
    capabilities = ChannelCapabilities(
        inbound_text=True,
        # 图片/文件需要 media_id 上传下载 + AES 解密，等有凭据联调时再开。
        inbound_image=False,
        inbound_document=False,
        reply_text=True,
        reply_markdown=True,
        streaming=True,
        group_chat=True,
        push=False,
        webhook=False,
        ack_body="",
    )

    def __init__(self) -> None:
        self._connectors: dict[int, WeComBotConnector] = {}

    def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
        bot_id = str(config.get("bot_id") or "").strip()
        secret = str(config.get("secret") or "").strip()
        if not bot_id:
            raise ValueError("bot_id 不能为空")
        if not secret:
            raise ValueError("secret 不能为空")
        ws_url = str(config.get("ws_url") or "").strip() or DEFAULT_WS_URL
        if not ws_url.startswith("wss://"):
            raise ValueError("ws_url 必须是 wss:// 地址")
        return {"bot_id": bot_id, "secret": secret, "ws_url": ws_url}

    def create_connector(
        self, channel, config: dict, *, on_message, on_status
    ) -> WeComBotConnector:
        connector = WeComBotConnector(
            channel_id=int(channel.id),
            bot_id=str(config.get("bot_id") or ""),
            secret=str(config.get("secret") or ""),
            ws_url=str(config.get("ws_url") or DEFAULT_WS_URL),
            on_message=on_message,
            on_status=on_status,
        )
        self._connectors[int(channel.id)] = connector
        return connector

    def detach(self, channel_id: int) -> None:
        self._connectors.pop(int(channel_id), None)

    def _connector(self, channel) -> WeComBotConnector:
        connector = self._connectors.get(int(channel.id))
        if connector is None:
            raise RuntimeError("企业微信渠道未连接，请检查渠道状态")
        return connector

    async def on_inbound(self, channel, message: InboundMessage) -> None:
        # 先发一帧空内容：企业微信客户端会显示「正在输入」的占位气泡。
        try:
            await self._connector(channel).push_stream(message, "", finished=False)
        except Exception:  # noqa: BLE001 - 占位失败不影响正式回复
            log.warning("企业微信渠道 #%s 占位帧发送失败", channel.id)

    async def send_stream_update(
        self, channel, message: InboundMessage, text: str, *, finished: bool
    ) -> None:
        await self._connector(channel).push_stream(message, text, finished=finished)

    async def send_reply(
        self, channel, message: InboundMessage, text: str
    ) -> None:
        # 非流式场景：一帧收尾即可。
        await self._connector(channel).push_stream(message, text, finished=True)


def _decode(raw: Any) -> Optional[dict[str, Any]]:
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str):
        return None
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return frame if isinstance(frame, dict) else None
