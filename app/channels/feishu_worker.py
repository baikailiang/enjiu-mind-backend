"""飞书 Channel 机器人通道进程。

启动：
    python -m app.channels.feishu_worker
    python -m app.channels.feishu_worker --channel-id 3

通过飞书 Channel SDK 建立 WebSocket 长连接，收到消息后在后台运行应用固定
版本的工作流，再把结果回复到原会话。消息 ID 落库去重，重复投递不会重复
运行。通道进程只启动一个实例；修改 App ID / Secret 后需要重启。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.secret_box import SecretDecryptError, decrypt_secret
from app.db.session import SessionLocal
from app.models.feishu_channel import (
    MESSAGE_FAILED,
    MESSAGE_IGNORED,
    MESSAGE_REPLIED,
    MESSAGE_RUNNING,
    STATUS_CONNECTED,
    STATUS_CONNECTING,
    STATUS_DISABLED,
    STATUS_ERROR,
    WfAppFeishuChannel,
    WfFeishuMessage,
)
from app.models.workflow_app import WfWorkflowApp
from app.services import workflow_app_service as app_service
from app.services import workflow_conversation_service as conversation_service
from app.services import workflow_input_service as assets
from app.services.answer_stream import AnswerStreamSelector

log = logging.getLogger("app.channels.feishu")

_BACKGROUND_TASKS: set[asyncio.Task] = set()
_UNSET = object()
_REPLY_KEYS = ("answer", "reply", "result", "content", "text", "output", "message")
_CONNECT_GRACE_SECONDS = 30.0
_TERMINAL_EVENTS = {"workflow.completed", "workflow.failed", "workflow.stopped"}
_CARD_INITIAL = "正在处理…\n\n> 工作流正在运行，结果会持续更新。"


def _on_task_done(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("飞书消息处理任务异常退出：%s", exc, exc_info=exc)


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_on_task_done)


def _truncate(text: str, limit: Optional[int] = None) -> str:
    value = str(text or "")
    max_chars = int(limit or settings.FEISHU_MAX_REPLY_CHARS or 15000)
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


def _card_spec(markdown: str) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "body": {
            "elements": [
                {"tag": "markdown", "content": _truncate(markdown)},
            ],
        },
    }


def _message_text(message) -> str:
    raw_type = str(getattr(message, "raw_content_type", "") or "").lower()
    if raw_type and raw_type not in ("text", "post"):
        return ""
    body = getattr(message, "body_text", None)
    if body is not None:
        return str(body).strip()
    return str(getattr(message, "content_text", "") or "").strip()


@dataclass
class _Attachment:
    kind: str
    file_key: str
    filename: str = ""


def _extract_attachments(message) -> list[_Attachment]:
    attachments: list[_Attachment] = []
    seen: set[str] = set()
    for resource in getattr(message, "resources", None) or []:
        kind = str(getattr(resource, "type", "") or "").strip().lower()
        key = str(getattr(resource, "file_key", "") or "").strip()
        if not key or key in seen:
            continue
        if kind == "image":
            seen.add(key)
            attachments.append(_Attachment("image", key))
        elif kind == "file":
            seen.add(key)
            filename = str(getattr(resource, "file_name", "") or "").strip()
            attachments.append(_Attachment("document", key, filename[:255]))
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


def _reply_target(message) -> Optional[str]:
    value = str(getattr(message, "message_id", "") or "").strip()
    return value or None


async def _send_reply(channel, message, text: str, reply_format: str, app_name: str) -> None:
    if channel is None:
        raise RuntimeError("飞书客户端不可用，无法回复")
    body = _truncate(text)
    if reply_format in ("markdown", "card"):
        payload: dict[str, Any] = {"markdown": body}
    else:
        payload = {"text": body}
    result = await channel.send(
        getattr(message, "chat_id", ""),
        payload,
        {"reply_to": _reply_target(message)},
    )
    if not getattr(result, "success", False):
        error = getattr(result, "error", None) or "发送失败"
        raise RuntimeError(f"飞书回复发送失败：{error}")
    log.info("飞书回复已发送：app=%s chars=%s", app_name, len(body))


async def _send_card(channel, message, markdown: str) -> str:
    result = await channel.send(
        getattr(message, "chat_id", ""),
        {"card": _card_spec(markdown)},
        {"reply_to": _reply_target(message)},
    )
    if not getattr(result, "success", False):
        error = getattr(result, "error", None) or "发送失败"
        raise RuntimeError(f"飞书卡片发送失败：{error}")
    return str(getattr(result, "message_id", "") or "")


async def _update_card(channel, message_id: str, markdown: str) -> None:
    result = await channel.update_card(message_id, _card_spec(markdown))
    if not getattr(result, "success", False):
        error = getattr(result, "error", None) or "更新失败"
        raise RuntimeError(f"飞书卡片更新失败：{error}")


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
        channel = db.get(WfAppFeishuChannel, int(channel_id))
        if channel is None:
            return None, "channel_missing"
        app = db.get(WfWorkflowApp, int(channel.app_id))
        sender = getattr(message, "sender", None)
        sender_id = getattr(message, "sender_id", None)
        if not sender_id and sender is not None:
            sender_id = getattr(sender, "open_id", None)
        row = WfFeishuMessage(
            tenant_id=int(channel.tenant_id),
            channel_id=int(channel.id),
            app_id=int(channel.app_id),
            message_id=str(getattr(message, "message_id", "") or "")[:128],
            chat_id=_short(getattr(message, "chat_id", None), 128),
            chat_type=_short(getattr(message, "chat_type", None), 32),
            sender_id=_short(sender_id, 128),
            sender_nick=_short(getattr(message, "sender_name", None), 128),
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
        row = db.get(WfFeishuMessage, int(row_id))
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
        channel = db.get(WfAppFeishuChannel, int(channel_id))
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


async def _finalize_row(
    incoming: _Incoming,
    text: str,
    *,
    status: str,
    run_id: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    update: dict[str, Any] = {
        "status": status,
        "reply_text": _truncate(text, 5000),
        "run_id": run_id,
    }
    if error:
        update["error_message"] = error[:2000]
    await asyncio.to_thread(_update_message, incoming.row_id, **update)


async def _reply_and_update(
    incoming: _Incoming,
    channel,
    message,
    text: str,
    *,
    status: str,
    run_id: Optional[int] = None,
    error: Optional[str] = None,
    card_message_id: Optional[str] = None,
) -> None:
    send_error: Optional[str] = None
    sent = False
    log.info(
        "飞书消息 #%s 准备发送回复：status=%s via=%s",
        incoming.row_id,
        status,
        "card" if incoming.reply_format == "card" else incoming.reply_format,
    )
    if incoming.reply_format == "card":
        try:
            if card_message_id:
                await _update_card(channel, card_message_id, text)
            else:
                await _send_card(channel, message, text)
            sent = True
            log.info("飞书消息 #%s 卡片回复成功", incoming.row_id)
        except Exception as exc:  # noqa: BLE001 - 卡片失败回退普通消息
            log.warning(
                "飞书消息 #%s 卡片回复失败，回退普通消息：%s",
                incoming.row_id,
                exc,
            )
    if not sent:
        try:
            fallback = "markdown" if incoming.reply_format == "card" else incoming.reply_format
            log.info("飞书消息 #%s 使用 %s 回退回复", incoming.row_id, fallback)
            await _send_reply(channel, message, text, fallback, incoming.app_name)
        except Exception as exc:  # noqa: BLE001 - 回复失败要落审计，但不能打断 worker
            log.warning("飞书消息 #%s 回复失败：%s", incoming.row_id, exc)
            send_error = str(exc)
            status = MESSAGE_FAILED
    errors = [item for item in (error, send_error) if item]
    await _finalize_row(
        incoming,
        text,
        status=status,
        run_id=run_id,
        error="；".join(errors)[:2000] if errors else None,
    )


async def _ignore(incoming: _Incoming, channel, message, reason: str) -> None:
    send_error: Optional[str] = None
    try:
        await _send_reply(channel, message, reason, "text", incoming.app_name)
    except Exception as exc:  # noqa: BLE001
        send_error = str(exc)
        log.warning("飞书消息 #%s 忽略提示发送失败：%s", incoming.row_id, exc)
    await _finalize_row(
        incoming,
        reason,
        status=MESSAGE_IGNORED,
        error="；".join(item for item in (reason, send_error) if item)[:2000],
    )


def _store_media(incoming: _Incoming, kind: str, filename: str, data: bytes) -> str:
    with SessionLocal() as db:  # type: ignore[call-arg]
        channel = db.get(WfAppFeishuChannel, incoming.channel_id)
        if channel is None:
            raise RuntimeError("渠道已删除")
        return app_service.store_channel_media(
            db,
            channel=channel,
            kind=kind,
            filename=filename,
            data=data,
        )


async def _prepare_media(
    channel,
    incoming: _Incoming,
    message,
    attachments: list[_Attachment],
) -> dict[str, Any]:
    images = [item for item in attachments if item.kind == "image"]
    documents = [item for item in attachments if item.kind == "document"]
    if images and not incoming.image_field:
        raise ValueError("这个应用没有配置图片输入，请联系管理员在飞书接入里映射图片参数。")
    if documents and not incoming.document_field:
        raise ValueError("这个应用没有配置文件输入，请联系管理员在飞书接入里映射文件参数。")
    if len(images) > 4:
        raise ValueError("一条消息最多接收 4 张图片，请分批发送。")
    if len(documents) > 1:
        raise ValueError("一条消息只能接收一个文件。")

    message_id = str(getattr(message, "message_id", "") or "file")[:32]
    extra: dict[str, Any] = {}
    if images:
        refs: list[str] = []
        max_bytes = assets.max_bytes_for_kind("image")
        for index, attachment in enumerate(images, start=1):
            data = await channel.download_resource(
                attachment.file_key,
                "image",
                message_id=getattr(message, "message_id", None),
            )
            if not data:
                raise RuntimeError("飞书图片下载失败")
            if len(data) > max_bytes:
                raise RuntimeError(f"图片超过上限 {max_bytes // 1024 // 1024}MB")
            filename = f"feishu-{message_id}-{index}.png"
            refs.append(
                await asyncio.to_thread(
                    _store_media, incoming, "image", filename, data
                )
            )
        extra[incoming.image_field] = refs[0] if len(refs) == 1 else refs
    if documents:
        attachment = documents[0]
        data = await channel.download_resource(
            attachment.file_key,
            "file",
            message_id=getattr(message, "message_id", None),
        )
        if not data:
            raise RuntimeError("飞书文件下载失败")
        max_bytes = assets.max_bytes_for_kind("document")
        if len(data) > max_bytes:
            raise RuntimeError(f"文件超过上限 {max_bytes // 1024 // 1024}MB")
        filename = attachment.filename or f"feishu-{message_id}.bin"
        extra[incoming.document_field] = await asyncio.to_thread(
            _store_media, incoming, "document", filename, data
        )
    return extra


async def _wait_finished(handle, timeout: float) -> bool:
    """等待运行结束；超时会停止运行。返回是否超时。"""
    try:
        await asyncio.wait_for(handle.finished.wait(), timeout=timeout)
        return False
    except asyncio.TimeoutError:
        handle.stop()
        try:
            await asyncio.wait_for(handle.finished.wait(), timeout=5)
        except Exception:  # noqa: BLE001 - 停止失败也要继续回复超时提示
            pass
        return True


async def _run_stream(
    channel,
    message,
    handle,
    plan,
    timeout: int,
) -> tuple[Any, str, bool]:
    """边跑边把增量推进 CardKit；返回 (SendResult, 累计文本, 是否超时)。"""
    accumulated = {"text": "", "timed_out": False}
    selector = AnswerStreamSelector(
        candidates=getattr(plan, "stream_candidates", None),
        fixed_node_id=plan.stream_node_id,
        event_type="node.delta",
    )

    async def producer(stream) -> None:
        await stream.set_content(_CARD_INITIAL)
        while True:
            event = await handle.queue.get()
            accepted = selector.accept(event)
            if accepted is not None:
                _, delta, _ = accepted
                if delta:
                    accumulated["text"] += delta
                    await stream.append(delta)
            if event.type in _TERMINAL_EVENTS:
                return

    async def watchdog() -> None:
        await asyncio.sleep(timeout)
        if not handle.finished.is_set():
            accumulated["timed_out"] = True
            handle.stop()

    watcher = asyncio.create_task(watchdog())
    result = None
    try:
        result = await asyncio.wait_for(
            channel.stream(
                getattr(message, "chat_id", ""),
                {"markdown": producer},
                {"reply_to": _reply_target(message)},
            ),
            timeout=timeout + 20,
        )
    except asyncio.TimeoutError:
        accumulated["timed_out"] = True
        handle.stop()
        raise
    finally:
        watcher.cancel()
        with contextlib.suppress(BaseException):
            await watcher
    return result, accumulated["text"], bool(accumulated["timed_out"])


async def _run_and_reply(
    incoming: _Incoming,
    channel,
    message,
    text: str,
    attachments: Optional[list[_Attachment]] = None,
) -> None:
    log.info(
        "飞书消息 #%s 回复准备：format=%s attachments=%s",
        incoming.row_id,
        incoming.reply_format,
        len(attachments or []),
    )

    try:
        extra = (
            await _prepare_media(channel, incoming, message, attachments or [])
            if attachments
            else {}
        )
    except Exception as exc:  # noqa: BLE001 - 媒体失败要回复用户
        log.warning("飞书消息 #%s 媒体处理失败：%s", incoming.row_id, exc)
        await _reply_and_update(
            incoming,
            channel,
            message,
            f"无法读取附件：{_friendly_error(exc)}",
            status=MESSAGE_FAILED,
            error=_friendly_error(exc),
        )
        return

    try:
        with SessionLocal() as db:  # type: ignore[call-arg]
            channel_row = db.get(WfAppFeishuChannel, incoming.channel_id)
            if channel_row is None:
                await _reply_and_update(
                    incoming,
                    channel,
                    message,
                    "渠道已删除",
                    status=MESSAGE_IGNORED,
                    error="渠道已删除",
                )
                return
            sender = getattr(message, "sender", None)
            sender_ref = getattr(message, "sender_id", None) or (
                getattr(sender, "open_id", None) if sender is not None else None
            )
            chat_ref = getattr(message, "chat_id", None)
            thread_ref = getattr(
                getattr(message, "conversation", None), "thread_id", None
            )
            conversation_key = (
                f"{chat_ref}\0{sender_ref}\0{thread_ref or ''}"
                if chat_ref and sender_ref
                else None
            )
            plan = app_service.prepare_channel_invoke(
                db,
                channel=channel_row,
                text=text,
                extra_inputs=extra,
                stream_updates=incoming.reply_format == "card",
                channel_label="飞书",
                trigger="feishu",
                conversation_key=conversation_key,
                conversation_channel=conversation_service.CHANNEL_FEISHU,
                conversation_user_text=_attachment_summary(text, attachments or []),
            )
            log.info(
                "飞书消息 #%s 运行计划：mode=%s stream_node=%s input_keys=%s",
                incoming.row_id,
                plan.mode,
                plan.stream_node_id,
                sorted(plan.inputs.keys()),
            )
    except HTTPException as exc:
        await _reply_and_update(
            incoming,
            channel,
            message,
            str(exc.detail),
            status=MESSAGE_FAILED,
            error=str(exc.detail),
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("飞书消息 #%s 准备工作流失败", incoming.row_id)
        await _reply_and_update(
            incoming,
            channel,
            message,
            "工作流准备失败，请稍后重试。",
            status=MESSAGE_FAILED,
            error=_friendly_error(exc),
        )
        return

    await asyncio.to_thread(
        _update_message, incoming.row_id, status=MESSAGE_RUNNING
    )
    try:
        handle = await app_service.start_invoke_run(plan)
        log.info("飞书消息 #%s 启动运行：run_id=%s", incoming.row_id, handle.run_id)
    except HTTPException as exc:
        await _reply_and_update(
            incoming,
            channel,
            message,
            str(exc.detail),
            status=MESSAGE_FAILED,
            error=str(exc.detail),
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("飞书消息 #%s 启动运行失败", incoming.row_id)
        await _reply_and_update(
            incoming,
            channel,
            message,
            "工作流启动失败，请稍后重试。",
            status=MESSAGE_FAILED,
            error=_friendly_error(exc),
        )
        return

    timeout = int(settings.FEISHU_REPLY_TIMEOUT_SECONDS or 300)
    stream_result = None
    streamed_text = ""
    timed_out = False
    stream_error: Optional[Exception] = None

    if plan.mode == "stream":
        try:
            stream_result, streamed_text, timed_out = await _run_stream(
                channel, message, handle, plan, timeout
            )
        except Exception as exc:  # noqa: BLE001 - 卡片失败仍要等运行结果并回复
            stream_error = exc
            if isinstance(exc, asyncio.TimeoutError):
                timed_out = True
            log.warning("飞书消息 #%s 流式回复失败，等待运行结束后回退：%s", incoming.row_id, exc)
    if timed_out:
        # 已经触发停止，给引擎一点时间收口并落库。
        await _wait_finished(handle, 15)
    else:
        timed_out = await _wait_finished(handle, timeout)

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
                channel,
                message,
                "运行结果读取失败，请稍后重试。",
                status=MESSAGE_FAILED,
                run_id=handle.run_id,
                error=str(exc.detail),
                card_message_id=getattr(stream_result, "message_id", None),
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
                channel=conversation_service.CHANNEL_FEISHU,
            )
        except Exception:  # noqa: BLE001 - 记忆写入失败不能影响回复
            log.exception("飞书消息 #%s 会话轮次回写失败", incoming.row_id)

    if timed_out:
        final = f"运行超过 {timeout} 秒，已停止。请缩短工作流耗时或稍后重试。"
        status = MESSAGE_FAILED
        error = "运行超时"
    elif payload.get("status") != "succeeded":
        error = str(payload.get("error_message") or payload.get("status") or "运行失败")
        final = f"工作流运行失败：{error}"
        status = MESSAGE_FAILED
    else:
        error = None
        final = format_reply(
            payload.get("outputs") or {},
            markdown=incoming.reply_format in ("markdown", "card"),
        )
        status = MESSAGE_REPLIED

    card_message_id = getattr(stream_result, "message_id", None)
    if (
        status == MESSAGE_REPLIED
        and stream_result is not None
        and final == streamed_text
    ):
        # 卡片已经展示完整内容，不必再覆盖一次。
        await _finalize_row(incoming, final, status=status, run_id=handle.run_id)
        return
    if stream_error is not None and card_message_id:
        # 流式失败时卡片可能没有正常收尾，回退为普通消息而不是更新卡片。
        card_message_id = None
    await _reply_and_update(
        incoming,
        channel,
        message,
        final,
        status=status,
        run_id=handle.run_id,
        error=error,
        card_message_id=card_message_id,
    )


async def handle_message(channel_id: int, channel, message) -> None:
    message_id = str(getattr(message, "message_id", "") or "").strip()
    if not message_id:
        log.warning("收到没有 messageId 的飞书消息，已忽略")
        return
    text = _message_text(message)
    attachments = _extract_attachments(message)
    audit_text = _attachment_summary(text, attachments)
    incoming, reason = await asyncio.to_thread(
        _claim_message, channel_id, message, audit_text
    )
    if incoming is None:
        if reason != "duplicate":
            log.warning("飞书渠道 #%s 收到消息但无法处理：%s", channel_id, reason)
        return
    if not incoming.is_enabled:
        await _ignore(incoming, channel, message, "这个飞书接入已停用，请联系管理员。")
        return
    if not incoming.app_enabled:
        await _ignore(incoming, channel, message, "这个应用已停用，请联系管理员。")
        return
    msg_type = str(getattr(message, "raw_content_type", "") or "").lower()
    if msg_type and msg_type not in ("text", "post", "image", "file"):
        await _ignore(incoming, channel, message, "目前支持文本、图片和文件消息。")
        return
    if not text and not attachments:
        await _ignore(incoming, channel, message, "请发送文字、图片或文件。")
        return
    max_input = int(settings.FEISHU_MAX_INPUT_CHARS or 8000)
    if len(text) > max_input:
        await _ignore(incoming, channel, message, f"消息过长，请控制在 {max_input} 字以内。")
        return
    if any(item.kind == "image" for item in attachments) and not incoming.image_field:
        await _ignore(incoming, channel, message, "这个应用没有配置图片输入，请联系管理员。")
        return
    if any(item.kind == "document" for item in attachments) and not incoming.document_field:
        await _ignore(incoming, channel, message, "这个应用没有配置文件输入，请联系管理员。")
        return
    await _run_and_reply(incoming, channel, message, text, attachments)


@dataclass
class _ChannelRow:
    id: int
    is_enabled: bool
    feishu_app_id: str
    secret_encrypted: str

    @property
    def fingerprint(self) -> str:
        raw = f"{self.feishu_app_id}\0{self.secret_encrypted}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass
class _Runtime:
    channel_id: int
    fingerprint: str
    started_at: float
    client: Any = None
    task: Optional[asyncio.Task] = None
    status: str = STATUS_CONNECTING
    credential_changed: bool = False
    logged_orphan: bool = False
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)


def _load_rows(only_id: Optional[int]) -> list[_ChannelRow]:
    with SessionLocal() as db:  # type: ignore[call-arg]
        stmt = select(WfAppFeishuChannel)
        if only_id is not None:
            stmt = stmt.where(WfAppFeishuChannel.id == int(only_id))
        rows = list(db.scalars(stmt.order_by(WfAppFeishuChannel.id)).all())
        return [
            _ChannelRow(
                id=int(row.id),
                is_enabled=bool(row.is_enabled),
                feishu_app_id=str(row.feishu_app_id),
                secret_encrypted=str(row.feishu_app_secret_encrypted),
            )
            for row in rows
        ]


def _build_channel(
    channel_id: int,
    feishu_app_id: str,
    secret: str,
    runtime: _Runtime,
):
    try:
        from lark_channel import FeishuChannel, SafetyConfig, TextBatchConfig
    except ImportError as exc:
        raise RuntimeError(
            "未安装 lark-channel-sdk，请先在通道进程所在环境执行 "
            "pip install lark-channel-sdk"
        ) from exc

    channel = FeishuChannel(
        app_id=feishu_app_id,
        app_secret=secret,
        # 一条消息一次运行：关掉默认的 600ms 文本合并。
        safety=SafetyConfig(text_batch=TextBatchConfig(delay_ms=0)),
    )

    async def on_message(message) -> None:
        _spawn(handle_message(channel_id, channel, message))

    async def on_error(error) -> None:
        # 出站发送失败也会走这里，不能据此把整条连接标成异常。
        log.warning("飞书渠道 #%s 运行错误：%s", channel_id, error)

    async def on_reconnecting() -> None:
        runtime.status = STATUS_CONNECTING
        await asyncio.to_thread(
            _write_channel_state,
            channel_id,
            status=STATUS_CONNECTING,
            heartbeat=True,
        )

    async def on_reconnected() -> None:
        runtime.status = STATUS_CONNECTED
        await asyncio.to_thread(
            _write_channel_state,
            channel_id,
            status=STATUS_CONNECTED,
            last_error=None,
            heartbeat=True,
            connected=True,
        )

    channel.on("message", on_message)
    channel.on("error", on_error)
    channel.on("reconnecting", on_reconnecting)
    channel.on("reconnected", on_reconnected)
    return channel


class _Manager:
    def __init__(self, only_id: Optional[int] = None) -> None:
        self.only_id = only_id
        self.runtimes: dict[int, _Runtime] = {}
        self.disabled_written: set[int] = set()
        self.empty_logged = False

    async def run(self) -> None:
        poll = float(settings.FEISHU_WORKER_POLL_SECONDS or 15.0)
        log.info("飞书通道进程启动，扫描间隔 %.0f 秒", poll)
        while True:
            try:
                await self._reconcile()
            except Exception:  # noqa: BLE001 - 单轮扫描失败不应结束进程
                log.exception("扫描飞书渠道失败")
            await asyncio.sleep(poll)

    async def _reconcile(self) -> None:
        rows = await asyncio.to_thread(_load_rows, self.only_id)
        if not rows and not self.empty_logged:
            log.warning("没有找到飞书渠道配置；保存配置后本进程会自动接入")
            self.empty_logged = True
        if rows:
            self.empty_logged = False
        by_id = {row.id: row for row in rows}

        for row in rows:
            runtime = self.runtimes.get(row.id)
            if not row.is_enabled:
                if row.id not in self.disabled_written:
                    await asyncio.to_thread(
                        _write_channel_state,
                        row.id,
                        status=STATUS_DISABLED,
                        heartbeat=True,
                    )
                    self.disabled_written.add(row.id)
                continue

            self.disabled_written.discard(row.id)
            if runtime is None:
                await self._start(row)
                continue

            if runtime.fingerprint != row.fingerprint:
                if not runtime.credential_changed:
                    log.warning(
                        "飞书渠道 #%s 的 App ID / Secret 已更新，请重启通道进程",
                        row.id,
                    )
                    await asyncio.to_thread(
                        _write_channel_state,
                        row.id,
                        status=STATUS_ERROR,
                        last_error="凭据已更新，请重启飞书通道进程",
                        heartbeat=True,
                    )
                    runtime.credential_changed = True
                else:
                    await asyncio.to_thread(
                        _write_channel_state, row.id, heartbeat=True
                    )
                continue

            if runtime.task is not None and runtime.task.done():
                exc = None
                if not runtime.task.cancelled():
                    exc = runtime.task.exception()
                log.error("飞书渠道 #%s 连接任务已结束：%s", row.id, exc)
                await asyncio.to_thread(
                    _write_channel_state,
                    row.id,
                    status=STATUS_ERROR,
                    last_error=str(exc or "连接已断开")[:500],
                    heartbeat=True,
                )
                self.runtimes.pop(row.id, None)
                continue

            await asyncio.to_thread(
                _write_channel_state,
                row.id,
                status=runtime.status,
                heartbeat=True,
                connected=runtime.status == STATUS_CONNECTED,
            )

        for channel_id, runtime in list(self.runtimes.items()):
            if channel_id in by_id:
                continue
            if runtime.logged_orphan:
                continue
            log.warning(
                "飞书渠道 #%s 的配置已删除；当前连接会保持到进程重启，收到消息将被忽略",
                channel_id,
            )
            runtime.logged_orphan = True

    async def _start(self, row: _ChannelRow) -> None:
        try:
            secret = await asyncio.to_thread(decrypt_secret, row.secret_encrypted)
        except SecretDecryptError as exc:
            log.error("飞书渠道 #%s 密钥无法解密：%s", row.id, exc)
            await asyncio.to_thread(
                _write_channel_state,
                row.id,
                status=STATUS_ERROR,
                last_error=str(exc),
                heartbeat=True,
            )
            return
        runtime = _Runtime(
            channel_id=row.id,
            fingerprint=row.fingerprint,
            started_at=time.monotonic(),
        )
        try:
            runtime.client = await asyncio.to_thread(
                _build_channel, row.id, row.feishu_app_id, secret, runtime
            )
        except Exception as exc:  # noqa: BLE001 - 依赖缺失或配置错误都要落到渠道状态
            log.error("飞书渠道 #%s 无法启动：%s", row.id, exc)
            await asyncio.to_thread(
                _write_channel_state,
                row.id,
                status=STATUS_ERROR,
                last_error=str(exc)[:500],
                heartbeat=True,
            )
            return
        runtime.task = asyncio.create_task(
            self._run_channel(runtime), name=f"feishu-channel-{row.id}"
        )
        self.runtimes[row.id] = runtime
        await asyncio.to_thread(
            _write_channel_state,
            row.id,
            status=STATUS_CONNECTING,
            last_error=None,
            heartbeat=True,
        )
        log.info("飞书渠道 #%s 开始连接（app_id=%s）", row.id, row.feishu_app_id)

    async def _run_channel(self, runtime: _Runtime) -> None:
        try:
            await runtime.client.start_background(timeout=_CONNECT_GRACE_SECONDS)
            runtime.status = STATUS_CONNECTED
            await asyncio.to_thread(
                _write_channel_state,
                runtime.channel_id,
                status=STATUS_CONNECTED,
                last_error=None,
                heartbeat=True,
                connected=True,
            )
            await runtime.stop_event.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            runtime.status = STATUS_ERROR
            log.exception("飞书渠道 #%s 连接异常", runtime.channel_id)
            await asyncio.to_thread(
                _write_channel_state,
                runtime.channel_id,
                status=STATUS_ERROR,
                last_error=str(exc)[:500],
                heartbeat=True,
            )
        finally:
            if runtime.client is not None:
                try:
                    await runtime.client.disconnect()
                except Exception:  # noqa: BLE001
                    log.warning("飞书渠道 #%s 断开连接失败", runtime.channel_id)

    async def shutdown(self) -> None:
        runtimes = list(self.runtimes.values())
        for runtime in runtimes:
            runtime.stop_event.set()
        tasks = [runtime.task for runtime in runtimes if runtime.task is not None]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        for runtime in runtimes:
            await asyncio.to_thread(
                _write_channel_state,
                runtime.channel_id,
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
    parser = argparse.ArgumentParser(description="飞书 Channel 机器人通道进程")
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
        log.info("飞书通道进程已停止")


if __name__ == "__main__":
    main()
