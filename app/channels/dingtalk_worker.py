"""钉钉 Stream 机器人通道进程。

启动：
    python -m app.channels.dingtalk_worker
    python -m app.channels.dingtalk_worker --channel-id 3

每条文本消息先 ACK，再在后台运行应用固定版本的工作流，最后通过
`sessionWebhook` 把最终输出回复到原会话。消息 ID 落库去重，重复投递
不会重复运行。通道进程只启动一个实例；修改 Client ID / Secret 后需要重启。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from typing import Any, Optional
from urllib.parse import unquote, urlparse

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.channels.dingtalk_format import adapt_markdown, adapt_text
from app.channels.dingtalk_media import (
    create_card,
    initial_card_text,
    prepare_channel_media,
    update_card,
)
from app.core.config import settings
from app.core.secret_box import SecretDecryptError, decrypt_secret
from app.db.session import SessionLocal
from app.models.dingtalk_channel import (
    MESSAGE_FAILED,
    MESSAGE_IGNORED,
    MESSAGE_REPLIED,
    MESSAGE_RUNNING,
    STATUS_CONNECTED,
    STATUS_CONNECTING,
    STATUS_DISABLED,
    STATUS_ERROR,
    WfAppDingTalkChannel,
    WfDingTalkMessage,
)
from app.models.workflow_app import WfWorkflowApp
from app.services import workflow_app_service as app_service
from app.services import workflow_conversation_service as conversation_service
from app.services import workflow_input_service as assets
from app.services.answer_stream import AnswerStreamSelector

log = logging.getLogger("app.channels.dingtalk")

_BACKGROUND_TASKS: set[asyncio.Task] = set()
_UNSET = object()
_REPLY_KEYS = ("answer", "reply", "result", "content", "text", "output", "message")
_CONNECT_GRACE_SECONDS = 30.0
_TERMINAL_EVENTS = {"workflow.completed", "workflow.failed", "workflow.stopped"}


def _on_task_done(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("钉钉消息处理任务异常退出：%s", exc, exc_info=exc)


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_on_task_done)


def _truncate(text: str, limit: Optional[int] = None) -> str:
    value = str(text or "")
    max_chars = int(limit or settings.DINGTALK_MAX_REPLY_CHARS or 15000)
    if len(value) <= max_chars:
        return value
    suffix = "\n\n（内容过长，已截断）"
    return value[: max(0, max_chars - len(suffix))] + suffix


def format_reply(outputs: dict[str, Any], *, markdown: bool = False) -> str:
    """从结束节点输出中挑一段最适合直接回给用户的内容。"""
    if not outputs:
        return "工作流已运行完成，但没有返回内容。"
    if not isinstance(outputs, dict):
        body = json.dumps(outputs, ensure_ascii=False, indent=2)
        return _truncate(f"```json\n{body}\n```" if markdown else body)
    value: Any = None
    found = False
    for key in _REPLY_KEYS:
        if key in outputs and outputs[key] not in (None, ""):
            value = outputs[key]
            found = True
            break
    if not found:
        if len(outputs) == 1:
            value = next(iter(outputs.values()))
        else:
            value = outputs
    if value is None:
        return "工作流已运行完成，但没有返回内容。"
    if isinstance(value, (dict, list)):
        body = json.dumps(value, ensure_ascii=False, indent=2)
        text = f"```json\n{body}\n```" if markdown else body
    else:
        text = str(value)
    return _truncate(text)


def _safe_webhook(url: str) -> Optional[str]:
    raw = str(url or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        return None
    if host != "dingtalk.com" and not host.endswith(".dingtalk.com"):
        return None
    return raw


def _reply_url(message) -> Optional[str]:
    url = _safe_webhook(getattr(message, "session_webhook", "") or "")
    if not url:
        return None
    expired = getattr(message, "session_webhook_expired_time", None)
    try:
        if expired and int(expired) <= int(time.time() * 1000):
            return None
    except (TypeError, ValueError):
        pass
    return url


def _message_text(message) -> str:
    text = getattr(message, "text", None)
    content = getattr(text, "content", "") if text is not None else ""
    if content:
        return str(content).strip()
    getter = getattr(message, "get_text_list", None)
    if callable(getter):
        try:
            parts = getter() or []
        except Exception:  # noqa: BLE001
            parts = []
        return "\n".join(str(part).strip() for part in parts if str(part).strip())
    return ""


@dataclass
class _Attachment:
    kind: str
    download_code: str
    filename: str = ""


def _extract_attachments(message, raw_data: Optional[dict]) -> list[_Attachment]:
    attachments: list[_Attachment] = []
    seen: set[str] = set()
    getter = getattr(message, "get_image_list", None)
    if callable(getter):
        try:
            codes = getter() or []
        except Exception:  # noqa: BLE001
            codes = []
        for code in codes:
            value = str(code or "").strip()
            if value and value not in seen:
                seen.add(value)
                attachments.append(_Attachment("image", value))

    msg_type = str((raw_data or {}).get("msgtype") or getattr(message, "message_type", "") or "")
    content = (raw_data or {}).get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            content = None
    if msg_type == "file" and isinstance(content, dict):
        code = str(content.get("downloadCode") or "").strip()
        if code and code not in seen:
            filename = str(
                content.get("fileName") or content.get("filename") or ""
            ).strip()
            attachments.append(_Attachment("document", code, filename[:255]))
    return attachments


def _attachment_summary(text: str, attachments: list[_Attachment]) -> str:
    parts = [text] if text else []
    images = sum(1 for item in attachments if item.kind == "image")
    files = [item for item in attachments if item.kind == "document"]
    if images:
        parts.append(f"[图片 x{images}]")
    for item in files:
        parts.append(f"[文件 {item.filename or '未命名'}]")
    return " ".join(parts).strip()


def _short(value: Any, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


async def _send_reply(message, text: str, reply_format: str, app_name: str) -> None:
    url = _reply_url(message)
    if not url:
        raise RuntimeError("钉钉会话回复地址无效或已过期")
    body = _truncate(text)
    staff_id = _short(getattr(message, "sender_staff_id", None), 128)
    if reply_format in ("markdown", "card"):
        body = _truncate(adapt_markdown(text))
        payload: dict[str, Any] = {
            "msgtype": "markdown",
            "markdown": {
                "title": (app_name or "工作流应用")[:64],
                "text": body,
            },
        }
    else:
        body = _truncate(adapt_text(text))
        payload = {"msgtype": "text", "text": {"content": body}}
    if staff_id:
        payload["at"] = {"atUserIds": [staff_id]}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(url, json=payload)
    except httpx.HTTPError as exc:
        raise RuntimeError("钉钉回复发送失败，请检查服务器网络") from exc
    if response.status_code >= 400:
        raise RuntimeError(f"钉钉回复发送失败（HTTP {response.status_code}）")
    try:
        data = response.json()
    except ValueError:
        data = {}
    errcode = data.get("errcode")
    if errcode not in (0, None):
        raise RuntimeError(f"钉钉回复失败（errcode={errcode}）")


@dataclass
class _Incoming:
    row_id: int
    tenant_id: int
    channel_id: int
    app_id: int
    app_name: str
    input_field: str
    image_field: str
    document_field: str
    reply_format: str
    is_enabled: bool
    app_enabled: bool


def _claim_message(channel_id: int, message, text: str) -> tuple[Optional[_Incoming], str]:
    """写入审计行并占用消息 ID；唯一约束保证同一条消息只运行一次。"""
    with SessionLocal() as db:  # type: ignore[call-arg]
        channel = db.get(WfAppDingTalkChannel, int(channel_id))
        if channel is None:
            return None, "channel_missing"
        app = db.get(WfWorkflowApp, int(channel.app_id))
        row = WfDingTalkMessage(
            tenant_id=int(channel.tenant_id),
            channel_id=int(channel.id),
            app_id=int(channel.app_id),
            message_id=str(getattr(message, "message_id", "") or "")[:128],
            conversation_id=_short(getattr(message, "conversation_id", None), 128),
            conversation_type=_short(getattr(message, "conversation_type", None), 32),
            sender_id=_short(getattr(message, "sender_id", None), 128),
            sender_staff_id=_short(getattr(message, "sender_staff_id", None), 128),
            sender_nick=_short(getattr(message, "sender_nick", None), 128),
            content=str(text or "")[:2000],
        )
        db.add(row)
        channel.last_message_at = datetime.now()
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None, "duplicate"
        db.refresh(row)
        return (
            _Incoming(
                row_id=int(row.id),
                tenant_id=int(channel.tenant_id),
                channel_id=int(channel.id),
                app_id=int(channel.app_id),
                app_name=str(app.name) if app is not None else "",
                input_field=str(channel.input_field or ""),
                image_field=str(channel.image_field or ""),
                document_field=str(channel.document_field or ""),
                reply_format=str(channel.reply_format or "text"),
                is_enabled=bool(channel.is_enabled),
                app_enabled=bool(app.is_enabled) if app is not None else False,
            ),
            "",
        )


def _update_message(row_id: int, **values: Any) -> None:
    with SessionLocal() as db:  # type: ignore[call-arg]
        row = db.get(WfDingTalkMessage, int(row_id))
        if row is None:
            return
        for key, value in values.items():
            setattr(row, key, value)
        db.commit()


def _write_channel_state(
    channel_id: int,
    *,
    status: Optional[str] = None,
    last_error: Any = _UNSET,
    heartbeat: bool = False,
    connected: bool = False,
) -> None:
    with SessionLocal() as db:  # type: ignore[call-arg]
        channel = db.get(WfAppDingTalkChannel, int(channel_id))
        if channel is None:
            return
        if status is not None and channel.status != status:
            if connected and channel.status != STATUS_CONNECTED:
                channel.last_connected_at = datetime.now()
            channel.status = status
        if last_error is not _UNSET:
            channel.last_error = last_error
        if heartbeat:
            channel.worker_heartbeat_at = datetime.now()
        db.commit()


def _friendly_error(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    text = str(exc or "").strip()
    if text and len(text) <= 300:
        return text
    return "工作流运行失败，请稍后重试"


async def _reply_and_update(
    incoming: _Incoming,
    message,
    text: str,
    *,
    status: str,
    run_id: Optional[int] = None,
    error: Optional[str] = None,
    card: Any = None,
) -> None:
    send_error: Optional[str] = None
    sent = False
    log.info(
        "钉钉消息 #%s 准备发送回复：status=%s via=%s",
        incoming.row_id,
        status,
        "card" if card is not None else incoming.reply_format,
    )
    if card is not None:
        try:
            await update_card(
                card,
                text,
                finalize=True,
                error=status == MESSAGE_FAILED,
            )
            sent = True
            log.info("钉钉消息 #%s 卡片回复成功", incoming.row_id)
        except Exception as exc:  # noqa: BLE001 - 卡片失败回退普通消息
            log.warning(
                "钉钉消息 #%s 更新卡片失败，回退普通消息：%s",
                incoming.row_id,
                exc,
            )
            card = None
    if not sent:
        try:
            fallback = "markdown" if incoming.reply_format == "card" else incoming.reply_format
            log.info("钉钉消息 #%s 使用 %s 回退回复", incoming.row_id, fallback)
            await _send_reply(message, text, fallback, incoming.app_name)
        except Exception as exc:  # noqa: BLE001 - 回复失败要落审计，但不能打断 worker
            log.warning("钉钉消息 #%s 回复失败：%s", incoming.row_id, exc)
            send_error = str(exc)
            status = MESSAGE_FAILED
    update: dict[str, Any] = {
        "status": status,
        "reply_text": _truncate(text, 5000),
        "run_id": run_id,
    }
    errors = [item for item in (error, send_error) if item]
    if errors:
        update["error_message"] = "；".join(errors)[:2000]
    await asyncio.to_thread(_update_message, incoming.row_id, **update)


async def _ignore(incoming: _Incoming, message, reason: str) -> None:
    await _reply_and_update(
        incoming, message, reason, status=MESSAGE_IGNORED, error=reason
    )


async def _consume_run_events(
    handle,
    target_node_id,
    on_delta,
    *,
    candidates=None,
) -> None:
    selector = AnswerStreamSelector(
        candidates=candidates,
        fixed_node_id=target_node_id,
        event_type="node.delta",
    )
    while True:
        event = await handle.queue.get()
        accepted = selector.accept(event)
        if accepted is not None:
            _, delta, _ = accepted
            if delta:
                try:
                    await on_delta(delta)
                except Exception:  # noqa: BLE001 - 单次卡片更新失败不能打断运行
                    log.exception("钉钉卡片流式更新失败")
        if event.type in _TERMINAL_EVENTS:
            return


async def _run_and_reply(
    incoming: _Incoming,
    message,
    text: str,
    attachments: Optional[list] = None,
    client=None,
) -> None:
    card = None
    if incoming.reply_format == "card":
        card = await create_card(client, message, incoming.app_name, initial_card_text())
    robot_code_present = bool(
        getattr(getattr(client, "credential", None), "client_id", "")
    )
    log.info(
        "钉钉消息 #%s 回复准备：format=%s card_created=%s attachments=%s robot_code_present=%s",
        incoming.row_id,
        incoming.reply_format,
        card is not None,
        len(attachments or []),
        robot_code_present,
    )

    try:
        extra = (
            await prepare_channel_media(incoming, message, attachments or [], client)
            if attachments
            else {}
        )
    except Exception as exc:  # noqa: BLE001 - 媒体失败要回复用户
        log.warning("钉钉消息 #%s 媒体处理失败：%s", incoming.row_id, exc)
        await _reply_and_update(
            incoming,
            message,
            f"无法读取附件：{_friendly_error(exc)}",
            status=MESSAGE_FAILED,
            error=_friendly_error(exc),
            card=card,
        )
        return

    try:
        with SessionLocal() as db:  # type: ignore[call-arg]
            channel = db.get(WfAppDingTalkChannel, incoming.channel_id)
            if channel is None:
                await _reply_and_update(
                    incoming,
                    message,
                    "渠道已删除",
                    status=MESSAGE_IGNORED,
                    error="渠道已删除",
                    card=card,
                )
                return
            conversation_key = None
            conversation_ref = getattr(message, "conversation_id", None)
            sender_ref = (
                getattr(message, "sender_staff_id", None)
                or getattr(message, "sender_id", None)
            )
            if conversation_ref and sender_ref:
                conversation_key = f"{conversation_ref}\0{sender_ref}"
            plan = app_service.prepare_channel_invoke(
                db,
                channel=channel,
                text=text,
                extra_inputs=extra,
                stream_updates=card is not None,
                conversation_key=conversation_key,
                conversation_channel=conversation_service.CHANNEL_DINGTALK,
                conversation_user_text=_attachment_summary(text, attachments or []),
            )
            log.info(
                "钉钉消息 #%s 运行计划：mode=%s stream_node=%s input_keys=%s",
                incoming.row_id,
                plan.mode,
                plan.stream_node_id,
                sorted(plan.inputs.keys()),
            )
    except HTTPException as exc:
        await _reply_and_update(
            incoming,
            message,
            str(exc.detail),
            status=MESSAGE_FAILED,
            error=str(exc.detail),
            card=card,
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("钉钉消息 #%s 准备工作流失败", incoming.row_id)
        await _reply_and_update(
            incoming,
            message,
            "工作流准备失败，请稍后重试。",
            status=MESSAGE_FAILED,
            error=_friendly_error(exc),
            card=card,
        )
        return

    await asyncio.to_thread(
        _update_message, incoming.row_id, status=MESSAGE_RUNNING
    )
    try:
        handle = await app_service.start_invoke_run(plan)
        log.info("钉钉消息 #%s 启动运行：run_id=%s", incoming.row_id, handle.run_id)
    except HTTPException as exc:
        await _reply_and_update(
            incoming,
            message,
            str(exc.detail),
            status=MESSAGE_FAILED,
            error=str(exc.detail),
            card=card,
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("钉钉消息 #%s 启动运行失败", incoming.row_id)
        await _reply_and_update(
            incoming,
            message,
            "工作流启动失败，请稍后重试。",
            status=MESSAGE_FAILED,
            error=_friendly_error(exc),
            card=card,
        )
        return

    accumulated = ""
    last_update = 0.0
    interval = float(settings.DINGTALK_CARD_UPDATE_INTERVAL_SECONDS or 1.5)
    delta_count = 0
    delta_chars = 0
    card_update_count = 0
    card_update_errors = 0

    async def on_delta(delta: str) -> None:
        nonlocal accumulated, last_update, delta_count, delta_chars
        nonlocal card_update_count, card_update_errors
        delta_count += 1
        delta_chars += len(delta)
        if card is None:
            return
        accumulated += delta
        now = time.monotonic()
        if now - last_update < interval:
            return
        last_update = now
        try:
            await update_card(card, accumulated)  # 节流推送，避免触发流式接口限流
            card_update_count += 1
        except Exception:
            card_update_errors += 1
            raise

    async def consume_events() -> None:
        await _consume_run_events(
            handle,
            plan.stream_node_id,
            on_delta,
            candidates=getattr(plan, "stream_candidates", None),
        )
        log.info(
            "钉钉消息 #%s 事件流结束：deltas=%s delta_chars=%s card_updates=%s card_update_errors=%s card=%s",
            incoming.row_id,
            delta_count,
            delta_chars,
            card_update_count,
            card_update_errors,
            card is not None,
        )

    consumer = asyncio.create_task(consume_events())
    consumer_stopped = False

    async def stop_consumer() -> None:
        nonlocal consumer_stopped
        if consumer_stopped:
            return
        consumer_stopped = True
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)

    timeout = int(settings.DINGTALK_REPLY_TIMEOUT_SECONDS or 300)
    try:
        await asyncio.wait_for(handle.finished.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        handle.stop()
        try:
            await asyncio.wait_for(handle.finished.wait(), timeout=5)
        except Exception:  # noqa: BLE001 - 停止失败也要继续回复超时提示
            pass
        await stop_consumer()
        await _reply_and_update(
            incoming,
            message,
            f"运行超过 {timeout} 秒，已停止。请缩短工作流耗时或稍后重试。",
            status=MESSAGE_FAILED,
            run_id=handle.run_id,
            error="运行超时",
            card=card,
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("钉钉消息 #%s 等待运行失败", incoming.row_id)
        await stop_consumer()
        await _reply_and_update(
            incoming,
            message,
            "工作流运行异常，请稍后重试。",
            status=MESSAGE_FAILED,
            run_id=handle.run_id,
            error=_friendly_error(exc),
            card=card,
        )
        return
    finally:
        await stop_consumer()

    with SessionLocal() as db:  # type: ignore[call-arg]
        try:
            payload = app_service.load_run_payload(
                db,
                tenant_id=plan.tenant_id,
                workflow_id=plan.workflow_id,
                app_id=plan.app_id,
                run_id=handle.run_id,
            )
        except HTTPException as exc:
            await _reply_and_update(
                incoming,
                message,
                "运行结果读取失败，请稍后重试。",
                status=MESSAGE_FAILED,
                run_id=handle.run_id,
                error=str(exc.detail),
                card=card,
            )
            return
        try:
            conversation_service.record_turn_for_run(
                db,
                conversation_id=plan.conversation_id,
                run_id=handle.run_id,
                user_content=plan.conversation_user_text,
                assistant_content=conversation_service.answer_text_from_outputs(
                    payload.get("outputs") or {}
                ),
                status=str(payload.get("status") or "failed"),
                memory_user_id=plan.user_id,
                tenant_id=plan.tenant_id,
                app_id=plan.app_id,
                workflow_id=plan.workflow_id,
                channel=conversation_service.CHANNEL_DINGTALK,
            )
        except Exception:  # noqa: BLE001 - 记忆写入失败不能影响回复
            log.exception("钉钉消息 #%s 会话轮次回写失败", incoming.row_id)

    if payload.get("status") != "succeeded":
        error = str(payload.get("error_message") or payload.get("status") or "运行失败")
        await _reply_and_update(
            incoming,
            message,
            f"工作流运行失败：{error}",
            status=MESSAGE_FAILED,
            run_id=handle.run_id,
            error=error,
            card=card,
        )
        return

    reply = format_reply(
        payload.get("outputs") or {},
        markdown=incoming.reply_format in ("markdown", "card"),
    )
    await _reply_and_update(
        incoming,
        message,
        reply,
        status=MESSAGE_REPLIED,
        run_id=handle.run_id,
        card=card,
    )

async def handle_message(channel_id: int, message, client=None, raw_data=None) -> None:
    message_id = str(getattr(message, "message_id", "") or "").strip()
    if not message_id:
        log.warning("收到没有 messageId 的钉钉消息，已忽略")
        return
    text = _message_text(message)
    attachments = _extract_attachments(message, raw_data)
    audit_text = _attachment_summary(text, attachments)
    incoming, reason = await asyncio.to_thread(
        _claim_message, channel_id, message, audit_text
    )
    if incoming is None:
        if reason != "duplicate":
            log.warning("钉钉渠道 #%s 收到消息但无法处理：%s", channel_id, reason)
        return
    if not incoming.is_enabled:
        await _ignore(incoming, message, "这个钉钉接入已停用，请联系管理员。")
        return
    if not incoming.app_enabled:
        await _ignore(incoming, message, "这个应用已停用，请联系管理员。")
        return
    msg_type = getattr(message, "message_type", None)
    if msg_type not in (None, "text", "picture", "richText", "file"):
        await _ignore(incoming, message, "目前支持文本、图片和文件消息。")
        return
    if not text and not attachments:
        await _ignore(incoming, message, "请发送文字、图片或文件。")
        return
    max_input = int(settings.DINGTALK_MAX_INPUT_CHARS or 8000)
    if len(text) > max_input:
        await _ignore(incoming, message, f"消息过长，请控制在 {max_input} 字以内。")
        return
    if any(item.kind == "image" for item in attachments) and not incoming.image_field:
        await _ignore(incoming, message, "这个应用没有配置图片输入，请联系管理员。")
        return
    if any(item.kind == "document" for item in attachments) and not incoming.document_field:
        await _ignore(incoming, message, "这个应用没有配置文件输入，请联系管理员。")
        return
    await _run_and_reply(incoming, message, text, attachments, client)


class _AppHandler:
    """最小回调处理器：解析消息、立即 ACK、后台运行工作流。"""

    def __init__(self, channel_id: int) -> None:
        self.channel_id = int(channel_id)
        self.dingtalk_client = None
        self.logger = log

    def pre_start(self) -> None:
        return

    async def raw_process(self, callback_message):
        from dingtalk_stream import AckMessage, ChatbotMessage
        from dingtalk_stream.frames import Headers

        ack = AckMessage()
        ack.code = AckMessage.STATUS_OK
        ack.headers.message_id = callback_message.headers.message_id
        ack.headers.content_type = Headers.CONTENT_TYPE_APPLICATION_JSON
        ack.message = "OK"
        try:
            message = ChatbotMessage.from_dict(callback_message.data)
        except Exception:  # noqa: BLE001
            log.exception("钉钉渠道 #%s 解析消息失败", self.channel_id)
            return ack
        _spawn(
            handle_message(
                self.channel_id,
                message,
                client=self.dingtalk_client,
                raw_data=callback_message.data,
            )
        )
        return ack


@dataclass
class _ChannelRow:
    id: int
    is_enabled: bool
    client_id: str
    secret_encrypted: str

    @property
    def fingerprint(self) -> str:
        raw = f"{self.client_id}\0{self.secret_encrypted}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass
class _Runtime:
    channel_id: int
    client: Any
    task: asyncio.Task
    fingerprint: str
    started_at: float
    status: str = STATUS_CONNECTING
    credential_changed: bool = False
    logged_orphan: bool = False


def _load_rows(only_id: Optional[int]) -> list[_ChannelRow]:
    with SessionLocal() as db:  # type: ignore[call-arg]
        stmt = select(WfAppDingTalkChannel)
        if only_id is not None:
            stmt = stmt.where(WfAppDingTalkChannel.id == int(only_id))
        rows = list(db.scalars(stmt.order_by(WfAppDingTalkChannel.id)).all())
        return [
            _ChannelRow(
                id=int(row.id),
                is_enabled=bool(row.is_enabled),
                client_id=str(row.client_id),
                secret_encrypted=str(row.client_secret_encrypted),
            )
            for row in rows
        ]


def _build_client(channel_id: int, client_id: str, secret: str):
    try:
        from dingtalk_stream import ChatbotMessage, Credential, DingTalkStreamClient
    except ImportError as exc:
        raise RuntimeError(
            "未安装 dingtalk-stream，请先在通道进程所在环境执行 "
            "pip install dingtalk-stream==0.24.3"
        ) from exc
    client = DingTalkStreamClient(Credential(client_id, secret))
    client.register_callback_handler(ChatbotMessage.TOPIC, _AppHandler(channel_id))
    return client


def _websocket_open(client) -> bool:
    websocket = getattr(client, "websocket", None)
    if websocket is None:
        return False
    state = getattr(websocket, "state", None)
    name = getattr(state, "name", "")
    if name:
        return name == "OPEN"
    return not bool(getattr(websocket, "closed", False))


async def _client_loop(channel_id: int, client) -> None:
    try:
        await client.start()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("钉钉渠道 #%s 连接异常", channel_id)
        await asyncio.to_thread(
            _write_channel_state,
            channel_id,
            status=STATUS_ERROR,
            last_error=str(exc)[:500],
            heartbeat=True,
        )


class _Manager:
    def __init__(self, only_id: Optional[int] = None) -> None:
        self.only_id = only_id
        self.runtimes: dict[int, _Runtime] = {}
        self.disabled_written: set[int] = set()
        self.empty_logged = False

    async def run(self) -> None:
        poll = float(settings.DINGTALK_WORKER_POLL_SECONDS or 15.0)
        log.info("钉钉通道进程启动，扫描间隔 %.0f 秒", poll)
        while True:
            try:
                await self._reconcile()
            except Exception:  # noqa: BLE001 - 单轮扫描失败不应结束进程
                log.exception("扫描钉钉渠道失败")
            await asyncio.sleep(poll)

    async def _reconcile(self) -> None:
        rows = await asyncio.to_thread(_load_rows, self.only_id)
        if not rows and not self.empty_logged:
            log.warning("没有找到钉钉渠道配置；保存配置后本进程会自动接入")
            self.empty_logged = True
        if rows:
            self.empty_logged = False
        by_id = {row.id: row for row in rows}

        for row in rows:
            runtime = self.runtimes.get(row.id)
            if not row.is_enabled:
                if row.id in self.disabled_written:
                    continue
                await asyncio.to_thread(
                    _write_channel_state,
                    row.id,
                    status=STATUS_DISABLED,
                    heartbeat=True,
                )
                if runtime is not None:
                    runtime.status = STATUS_DISABLED
                self.disabled_written.add(row.id)
                continue

            self.disabled_written.discard(row.id)
            if runtime is None:
                await self._start(row)
                continue

            if runtime.fingerprint != row.fingerprint:
                if not runtime.credential_changed:
                    log.warning(
                        "钉钉渠道 #%s 的 Client ID / Secret 已更新，请重启通道进程",
                        row.id,
                    )
                    await asyncio.to_thread(
                        _write_channel_state,
                        row.id,
                        status=STATUS_ERROR,
                        last_error="凭据已更新，请重启钉钉通道进程",
                        heartbeat=True,
                    )
                    runtime.credential_changed = True
                else:
                    await asyncio.to_thread(
                        _write_channel_state, row.id, heartbeat=True
                    )
                continue

            if runtime.task.done():
                exc = None
                if not runtime.task.cancelled():
                    exc = runtime.task.exception()
                log.error("钉钉渠道 #%s 连接任务已结束：%s", row.id, exc)
                await asyncio.to_thread(
                    _write_channel_state,
                    row.id,
                    status=STATUS_ERROR,
                    last_error=str(exc or "连接已断开")[:500],
                    heartbeat=True,
                )
                self.runtimes.pop(row.id, None)
                continue

            connected = _websocket_open(runtime.client)
            if connected:
                status = STATUS_CONNECTED
                last_error: Any = None
            else:
                status = STATUS_CONNECTING
                last_error = None
                if time.monotonic() - runtime.started_at > _CONNECT_GRACE_SECONDS:
                    status = STATUS_ERROR
                    last_error = "连接钉钉失败，请检查 Client ID / Secret 与服务器网络"
            await asyncio.to_thread(
                _write_channel_state,
                row.id,
                status=status,
                last_error=last_error,
                heartbeat=True,
                connected=connected,
            )
            runtime.status = status

        for channel_id, runtime in list(self.runtimes.items()):
            if channel_id in by_id:
                continue
            if runtime.logged_orphan:
                continue
            log.warning(
                "钉钉渠道 #%s 的配置已删除；当前连接会保持到进程重启，收到消息将被忽略",
                channel_id,
            )
            runtime.logged_orphan = True

    async def _start(self, row: _ChannelRow) -> None:
        try:
            secret = await asyncio.to_thread(decrypt_secret, row.secret_encrypted)
        except SecretDecryptError as exc:
            log.error("钉钉渠道 #%s 密钥无法解密：%s", row.id, exc)
            await asyncio.to_thread(
                _write_channel_state,
                row.id,
                status=STATUS_ERROR,
                last_error=str(exc),
                heartbeat=True,
            )
            return
        try:
            client = await asyncio.to_thread(
                _build_client, row.id, row.client_id, secret
            )
        except Exception as exc:  # noqa: BLE001 - 依赖缺失或配置错误都要落到渠道状态
            log.error("钉钉渠道 #%s 无法启动：%s", row.id, exc)
            await asyncio.to_thread(
                _write_channel_state,
                row.id,
                status=STATUS_ERROR,
                last_error=str(exc)[:500],
                heartbeat=True,
            )
            return
        task = asyncio.create_task(
            _client_loop(row.id, client), name=f"dingtalk-channel-{row.id}"
        )
        self.runtimes[row.id] = _Runtime(
            channel_id=row.id,
            client=client,
            task=task,
            fingerprint=row.fingerprint,
            started_at=time.monotonic(),
        )
        await asyncio.to_thread(
            _write_channel_state,
            row.id,
            status=STATUS_CONNECTING,
            last_error=None,
            heartbeat=True,
        )
        log.info("钉钉渠道 #%s 开始连接（client_id=%s）", row.id, row.client_id)

    async def shutdown(self) -> None:
        channel_ids = list(self.runtimes)
        tasks = [runtime.task for runtime in self.runtimes.values()]
        for task in tasks:
            task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=3)
            for task in pending:
                task.cancel()
        for channel_id in channel_ids:
            await asyncio.to_thread(
                _write_channel_state,
                channel_id,
                status="offline",
                heartbeat=False,
            )
        self.runtimes.clear()


async def _run(only_id: Optional[int]) -> None:
    manager = _Manager(only_id)
    try:
        await manager.run()
    finally:
        await manager.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="钉钉 Stream 机器人通道进程")
    parser.add_argument(
        "--channel-id",
        type=int,
        default=None,
        help="只启动指定渠道 ID（默认启动所有启用的渠道）",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("app").setLevel(logging.INFO)
    try:
        asyncio.run(_run(args.channel_id))
    except KeyboardInterrupt:
        log.info("钉钉通道进程已停止")


if __name__ == "__main__":
    main()
