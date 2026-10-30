"""通用渠道的业务层：配置 CRUD、消息幂等、运行工作流、回复平台。

平台差异全部在 `app/channels/generic/` 的适配器里；这里刻意与平台无关，
钉钉、飞书的现有链路（各自的表、service、worker）完全不经过本模块。

一次入站消息的生命周期：

    平台回调 ──► claim_message（唯一键去重）
              ──► 立即应答（平台 5 秒限制，见 endpoint）
              ──► run_and_reply（后台任务）
                    ├─ 附件落成输入资产（asset://id）
                    ├─ prepare_channel_invoke（复用应用层的输入映射 + 会话记忆 + 日限额）
                    ├─ start_invoke_run（复用工作流引擎）
                    └─ adapter.send_reply（被动回复 / 客服消息由适配器决定）
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import asdict
from datetime import datetime
from typing import Any, Optional

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.channels.generic import registry
from app.channels.generic.base import BaseChannelAdapter, InboundMessage
from app.core import secret_box
from app.core.config import settings
from app.db.session import SessionLocal
from app.models.app_channel import (
    MESSAGE_FAILED,
    MESSAGE_IGNORED,
    MESSAGE_REPLIED,
    MESSAGE_RUNNING,
    REPLY_FORMATS,
    STATUS_CONNECTED,
    STATUS_DISABLED,
    STATUS_PENDING,
    WfAppChannel,
    WfAppChannelMessage,
)
from app.services import workflow_app_service as app_service
from app.services import workflow_conversation_service as conversation_service
from app.services import workflow_input_service as assets
from app.services.answer_stream import AnswerStreamSelector

log = logging.getLogger(__name__)

#: 与钉钉 / 飞书保持一致的单条消息附件上限。
MAX_IMAGES = 4
MAX_DOCUMENTS = 1

#: 引擎的终止事件，流式消费到它们就停止等待。
_TERMINAL_EVENTS = {"workflow.completed", "workflow.failed", "workflow.stopped"}

#: 配置里这些字段一律只回掩码。
_SENSITIVE_HINTS = ("secret", "token", "password", "aeskey", "aes_key", "apikey", "api_key")


# ============================================================
# 配置：加密、脱敏、指纹
# ============================================================
def _is_sensitive(key: str) -> bool:
    lowered = str(key or "").lower()
    # 只叫 key 的字段也按敏感处理（部分平台的配置键就是 key）。
    if lowered == "key":
        return True
    return any(hint in lowered for hint in _SENSITIVE_HINTS)


def _mask_config(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {k: _mask_config(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_config(item, key) for item in value]
    if isinstance(value, str) and key and _is_sensitive(key):
        return secret_box.mask_secret(value)
    return value


def encrypt_config(config: dict[str, Any]) -> str:
    return secret_box.encrypt_secret(json.dumps(config, ensure_ascii=False, sort_keys=True))


def load_config(channel: WfAppChannel) -> dict[str, Any]:
    """解密渠道配置。密文损坏时抛 409，提示管理员重新保存。"""
    try:
        raw = secret_box.decrypt_secret(channel.config_encrypted)
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001 - 解密/JSON 失败都按同一种处理
        raise HTTPException(
            status_code=409, detail="渠道配置无法解密，请重新保存渠道配置"
        ) from exc
    return data if isinstance(data, dict) else {}


def config_fingerprint(config: dict[str, Any]) -> str:
    payload = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def channel_label(channel_type: str) -> str:
    adapter = registry.get_adapter(channel_type)
    return adapter.display_name if adapter is not None else channel_type


def allowed_channel_types() -> list[dict[str, Any]]:
    """面板用：当前已注册的渠道类型及其能力。"""
    return [
        {
            "channel_type": adapter.channel_type,
            "display_name": adapter.display_name,
            "capabilities": asdict(adapter.capabilities),
        }
        for adapter in registry.registered_adapters()
    ]


# ============================================================
# 配置 CRUD
# ============================================================
def get_channel(db: Session, *, tenant_id: int, channel_id: int) -> WfAppChannel:
    channel = db.get(WfAppChannel, int(channel_id))
    if channel is None or int(channel.tenant_id) != int(tenant_id):
        raise HTTPException(status_code=404, detail="渠道不存在")
    return channel


def list_channels(db: Session, *, tenant_id: int, app_id: int) -> list[WfAppChannel]:
    app_service.get_app(db, tenant_id, app_id)
    return list(
        db.scalars(
            select(WfAppChannel)
            .where(
                WfAppChannel.tenant_id == int(tenant_id),
                WfAppChannel.app_id == int(app_id),
            )
            .order_by(WfAppChannel.id)
        ).all()
    )


def _validated_config(adapter: BaseChannelAdapter, config: dict[str, Any]) -> dict[str, Any]:
    try:
        return adapter.validate_config(dict(config or {}))
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"{adapter.display_name}配置不合法：{exc}"
        ) from exc


def _validated_reply_format(value: str) -> str:
    reply_format = str(value or "").strip()
    if reply_format not in REPLY_FORMATS:
        raise HTTPException(status_code=400, detail="回复格式只能是 text / markdown / card")
    return reply_format


def create_channel(
    db: Session,
    *,
    tenant_id: int,
    app_id: int,
    user_id: int,
    channel_type: str,
    display_name: str,
    config: dict[str, Any],
    input_field: Optional[str] = None,
    image_field: Optional[str] = None,
    document_field: Optional[str] = None,
    reply_format: str = "text",
    is_enabled: bool = True,
) -> WfAppChannel:
    adapter = registry.get_adapter(channel_type)
    if adapter is None:
        raise HTTPException(status_code=400, detail=f"不支持的渠道类型：{channel_type}")
    app_service.get_app(db, tenant_id, app_id)

    name = str(display_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="渠道名称不能为空")
    if len(name) > 64:
        raise HTTPException(status_code=400, detail="渠道名称最长 64 个字符")

    normalized = _validated_config(adapter, config)
    channel = WfAppChannel(
        tenant_id=int(tenant_id),
        app_id=int(app_id),
        channel_type=adapter.channel_type,
        display_name=name,
        config_encrypted=encrypt_config(normalized),
        config_fingerprint=config_fingerprint(normalized),
        input_field=str(input_field or "").strip(),
        image_field=(str(image_field).strip() or None) if image_field else None,
        document_field=(str(document_field).strip() or None) if document_field else None,
        reply_format=_validated_reply_format(reply_format),
        is_enabled=bool(is_enabled),
        status=STATUS_PENDING if is_enabled else STATUS_DISABLED,
        created_by=int(user_id),
    )
    db.add(channel)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail=f"同名渠道已存在：{name}"
        ) from exc
    db.refresh(channel)
    return channel


def update_channel(
    db: Session,
    *,
    tenant_id: int,
    channel_id: int,
    user_id: int,
    display_name: Optional[str] = None,
    config: Optional[dict[str, Any]] = None,
    input_field: Optional[str] = None,
    image_field: Optional[str] = None,
    document_field: Optional[str] = None,
    reply_format: Optional[str] = None,
    is_enabled: Optional[bool] = None,
) -> WfAppChannel:
    channel = get_channel(db, tenant_id=tenant_id, channel_id=channel_id)
    adapter = registry.get_adapter(channel.channel_type)
    if adapter is None:
        raise HTTPException(
            status_code=409, detail=f"渠道适配器未安装：{channel.channel_type}"
        )

    if display_name is not None:
        name = str(display_name).strip()
        if not name:
            raise HTTPException(status_code=400, detail="渠道名称不能为空")
        if len(name) > 64:
            raise HTTPException(status_code=400, detail="渠道名称最长 64 个字符")
        channel.display_name = name

    if config is not None:
        normalized = _validated_config(adapter, config)
        channel.config_encrypted = encrypt_config(normalized)
        channel.config_fingerprint = config_fingerprint(normalized)
        # 凭据变了：长连接型渠道需要重建连接，这里只把状态打回 pending。
        channel.status = STATUS_PENDING if channel.is_enabled else STATUS_DISABLED
        channel.last_error = None

    if input_field is not None:
        channel.input_field = str(input_field).strip()
    if image_field is not None:
        channel.image_field = str(image_field).strip() or None
    if document_field is not None:
        channel.document_field = str(document_field).strip() or None
    if reply_format is not None:
        channel.reply_format = _validated_reply_format(reply_format)
    if is_enabled is not None:
        channel.is_enabled = bool(is_enabled)
        channel.status = (
            STATUS_PENDING if channel.is_enabled else STATUS_DISABLED
        )

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail=f"同名渠道已存在：{channel.display_name}"
        ) from exc
    db.refresh(channel)
    return channel


def delete_channel(db: Session, *, tenant_id: int, channel_id: int) -> None:
    """删除渠道与它的消息记录。

    会话记录不在这里删：会话键是 `(渠道类型, channel.id, 平台会话)` 的哈希，
    渠道删除后这些记录不会再被命中，保留下来也读不到。
    """
    channel = get_channel(db, tenant_id=tenant_id, channel_id=channel_id)
    db.execute(delete(WfAppChannelMessage).where(WfAppChannelMessage.channel_id == channel.id))
    db.delete(channel)
    db.commit()


def channel_out(channel: WfAppChannel) -> dict[str, Any]:
    """管理接口的返回体：配置里的敏感字段一律掩码。"""
    try:
        config = load_config(channel)
    except HTTPException:
        # 密文损坏时不要让整个列表页 500，回一个明显的占位。
        config = {"_error": "配置无法解密"}
    adapter = registry.get_adapter(channel.channel_type)
    return {
        "id": int(channel.id),
        "app_id": int(channel.app_id),
        "channel_type": channel.channel_type,
        "display_name": channel.display_name,
        "channel_label": adapter.display_name if adapter else channel.channel_type,
        "capabilities": asdict(adapter.capabilities) if adapter else None,
        "config_masked": _mask_config(config),
        "input_field": channel.input_field,
        "image_field": channel.image_field,
        "document_field": channel.document_field,
        "reply_format": channel.reply_format,
        "is_enabled": bool(channel.is_enabled),
        "status": channel.status,
        "last_error": channel.last_error,
        "last_connected_at": channel.last_connected_at,
        "last_message_at": channel.last_message_at,
        "worker_heartbeat_at": channel.worker_heartbeat_at,
        "callback_path": callback_path(channel),
        "created_at": channel.created_at,
        "updated_at": channel.updated_at,
    }


def callback_path(channel: WfAppChannel) -> Optional[str]:
    """webhook 型渠道的回调路径；长连接型返回 None。"""
    adapter = registry.get_adapter(channel.channel_type)
    if adapter is None or not adapter.capabilities.webhook:
        return None
    return f"/api/v1/channels/{channel.channel_type}/{int(channel.id)}/callback"


def summary_for_app(
    db: Session, *, tenant_id: int, app_id: int
) -> dict[str, Any]:
    """「接入渠道」总览用的企业微信卡片摘要。

    通用渠道允许多个实例，这里聚合为一张卡片：任何一个启用即视为已接入，
    有异常优先显示异常，全部连接才算「已连接」。
    """
    rows = list(
        db.scalars(
            select(WfAppChannel).where(
                WfAppChannel.tenant_id == int(tenant_id),
                WfAppChannel.app_id == int(app_id),
                WfAppChannel.channel_type == "wecom_bot",
            )
        ).all()
    )
    if not rows:
        return {
            "configured": False,
            "is_enabled": False,
            "status": "not_configured",
            "detail": "未配置",
        }
    enabled = [row for row in rows if row.is_enabled]
    if not enabled:
        return {
            "configured": True,
            "is_enabled": False,
            "status": "disabled",
            "detail": "已停用",
        }
    statuses = [row.status for row in enabled]
    if "error" in statuses:
        detail = next(
            (str(row.last_error) for row in enabled if row.status == "error" and row.last_error),
            "通道异常",
        )
        return {"configured": True, "is_enabled": True, "status": "error", "detail": detail}
    if all(status == STATUS_CONNECTED for status in statuses):
        detail = "已连接"
        status = STATUS_CONNECTED
    elif "connecting" in statuses:
        detail = "连接中"
        status = "connecting"
    else:
        detail = "等待通道进程"
        status = STATUS_PENDING
    return {
        "configured": True,
        "is_enabled": True,
        "status": status,
        "detail": detail,
    }


def message_out(row: WfAppChannelMessage) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "channel_id": int(row.channel_id),
        "app_id": int(row.app_id),
        "external_message_id": row.external_message_id,
        "conversation_key": row.conversation_key,
        "sender_id": row.sender_id,
        "sender_name": row.sender_name,
        "message_type": row.message_type,
        "content": row.content,
        "run_id": row.run_id,
        "status": row.status,
        "reply_text": row.reply_text,
        "error_message": row.error_message,
        "created_at": row.created_at,
    }


def list_messages(
    db: Session, *, tenant_id: int, channel_id: int, limit: int = 50
) -> list[WfAppChannelMessage]:
    channel = get_channel(db, tenant_id=tenant_id, channel_id=channel_id)
    return list(
        db.scalars(
            select(WfAppChannelMessage)
            .where(WfAppChannelMessage.channel_id == channel.id)
            .order_by(WfAppChannelMessage.id.desc())
            .limit(max(1, min(int(limit), 200)))
        ).all()
    )


# ============================================================
# 入站消息：幂等 + 附件
# ============================================================
def claim_message(
    db: Session, channel: WfAppChannel, inbound: InboundMessage
) -> Optional[int]:
    """插入幂等行。同一 `(channel_id, external_message_id)` 已存在时返回 None。"""
    external_id = str(inbound.external_message_id or "").strip()
    if not external_id:
        raise HTTPException(status_code=400, detail="渠道未提供消息 ID，无法保证幂等")
    if len(external_id) > 191:
        external_id = external_id[:191]

    message_type = "text"
    if inbound.images:
        message_type = "image"
    elif inbound.documents:
        message_type = "document"

    row = WfAppChannelMessage(
        tenant_id=int(channel.tenant_id),
        channel_id=int(channel.id),
        app_id=int(channel.app_id),
        external_message_id=external_id,
        conversation_key=str(inbound.conversation_key or "")[:191],
        sender_id=str(inbound.sender_id or "")[:128],
        sender_name=str(inbound.sender_name or "")[:128],
        message_type=message_type,
        content=str(inbound.text or ""),
    )
    db.add(row)
    try:
        channel.last_message_at = datetime.now()
        if channel.status in (STATUS_PENDING, STATUS_DISABLED) and channel.is_enabled:
            # webhook 型渠道：能收到回调就说明平台侧配置通了。
            channel.status = STATUS_CONNECTED
            channel.last_connected_at = datetime.now()
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    db.refresh(row)
    return int(row.id)


def _touch_message(
    message_row_id: int,
    *,
    status: str,
    run_id: Optional[int] = None,
    reply_text: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    with SessionLocal() as db:  # type: ignore[call-arg]
        row = db.get(WfAppChannelMessage, int(message_row_id))
        if row is None:
            return
        row.status = status
        if run_id is not None:
            row.run_id = int(run_id)
        if reply_text is not None:
            row.reply_text = reply_text
        if error is not None:
            row.error_message = error
        db.commit()


def _store_media(
    db: Session, channel: WfAppChannel, *, kind: str, filename: str, data: bytes
) -> str:
    """把附件落到应用执行身份名下的输入资产，返回 asset://id。"""
    if kind not in assets.ASSET_KINDS:
        raise HTTPException(status_code=400, detail="附件类型只能是 document 或 image")
    app = app_service.get_app(db, channel.tenant_id, channel.app_id)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用")
    max_bytes = assets.max_bytes_for_kind(kind)
    if max_bytes and len(data) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"附件超过上限 {max_bytes // 1024 // 1024}MB：{filename}",
        )
    # 复用应用层唯一的执行身份判定，避免两处口径不一致。
    user_id = app_service._execution_user_id(db, app)
    try:
        asset = assets.store_upload(
            db,
            tenant_id=int(app.tenant_id),
            workflow_id=int(app.workflow_id),
            uploader_id=int(user_id),
            kind=kind,
            filename=filename,
            data=data,
        )
    except assets.InputAssetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except assets.InputAssetStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return assets.asset_ref(asset.id)


def _build_extra_inputs(
    db: Session, channel: WfAppChannel, inbound: InboundMessage
) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    if inbound.images:
        if len(inbound.images) > MAX_IMAGES:
            raise HTTPException(status_code=400, detail=f"图片最多 {MAX_IMAGES} 张")
        field = str(channel.image_field or "").strip()
        if not field:
            raise HTTPException(
                status_code=400, detail="收到图片，但该渠道没有配置图片输入参数"
            )
        refs = [
            _store_media(db, channel, kind="image", filename=item.filename, data=item.content)
            for item in inbound.images
        ]
        extra[field] = refs[0] if len(refs) == 1 else refs

    if inbound.documents:
        if len(inbound.documents) > MAX_DOCUMENTS:
            raise HTTPException(status_code=400, detail=f"文件最多 {MAX_DOCUMENTS} 个")
        field = str(channel.document_field or "").strip()
        if not field:
            raise HTTPException(
                status_code=400, detail="收到文件，但该渠道没有配置文件输入参数"
            )
        item = inbound.documents[0]
        extra[field] = _store_media(
            db, channel, kind="document", filename=item.filename, data=item.content
        )
    return extra


def _user_text(inbound: InboundMessage) -> str:
    """写进会话历史的用户消息：文本 + 附件摘要（附件本身不进历史）。"""
    parts = [str(inbound.text or "").strip()]
    if inbound.images:
        parts.append(f"（收到 {len(inbound.images)} 张图片）")
    if inbound.documents:
        parts.append(f"（收到 {len(inbound.documents)} 个文件）")
    return " ".join(part for part in parts if part)


def _clip(text: str) -> str:
    limit = int(getattr(settings, "GENERIC_CHANNEL_MAX_REPLY_CHARS", 15000) or 15000)
    value = str(text or "")
    if len(value) <= limit:
        return value
    suffix = "\n\n（内容过长，已截断）"
    return value[: max(0, limit - len(suffix))] + suffix


# ============================================================
# 运行链路
# ============================================================
async def _safe_send(
    adapter: BaseChannelAdapter,
    channel: WfAppChannel,
    inbound: InboundMessage,
    text: str,
) -> bool:
    try:
        await adapter.send_reply(channel, inbound, _clip(text))
        return True
    except Exception:  # noqa: BLE001 - 回复失败不能盖掉真实原因
        log.exception("渠道 #%s 回复失败", channel.id)
        return False


async def run_and_reply(
    channel_id: int, message_row_id: int, inbound: InboundMessage
) -> None:
    """后台任务：把一条入站消息跑成一次工作流运行，并把结果回给平台。"""
    adapter = None
    with SessionLocal() as db:  # type: ignore[call-arg]
        channel = db.get(WfAppChannel, int(channel_id))
        if channel is None:
            _touch_message(message_row_id, status=MESSAGE_IGNORED, error="渠道已删除")
            return
        adapter = registry.get_adapter(channel.channel_type)
        if adapter is None:
            _touch_message(
                message_row_id,
                status=MESSAGE_FAILED,
                error=f"渠道适配器未安装：{channel.channel_type}",
            )
            return
        if not channel.is_enabled:
            _touch_message(message_row_id, status=MESSAGE_IGNORED, error="渠道已停用")
            return
        try:
            extra = _build_extra_inputs(db, channel, inbound)
            plan = app_service.prepare_channel_invoke(
                db,
                channel=channel,
                text=inbound.text,
                extra_inputs=extra,
                # 支持流式的平台（如企微机器人）才让引擎开流式节点。
                stream_updates=bool(adapter.capabilities.streaming),
                channel_label=adapter.display_name,
                trigger=channel.channel_type,
                conversation_key=inbound.conversation_key or None,
                conversation_channel=channel.channel_type,
                conversation_user_text=_user_text(inbound),
            )
        except HTTPException as exc:
            detail = str(exc.detail)
            _touch_message(message_row_id, status=MESSAGE_FAILED, error=detail)
            await _safe_send(adapter, channel, inbound, detail)
            return
        except Exception as exc:  # noqa: BLE001 - 任何准备失败都要回一句人话
            log.exception("渠道 #%s 准备工作流失败", channel.id)
            detail = "工作流准备失败，请稍后重试。"
            _touch_message(message_row_id, status=MESSAGE_FAILED, error=str(exc))
            await _safe_send(adapter, channel, inbound, detail)
            return
        tenant_id = int(plan.tenant_id)
        workflow_id = int(plan.workflow_id)
        app_id = int(plan.app_id)

    _touch_message(message_row_id, status=MESSAGE_RUNNING)
    try:
        handle = await app_service.start_invoke_run(plan)
    except HTTPException as exc:
        detail = str(exc.detail)
        _touch_message(message_row_id, status=MESSAGE_FAILED, error=detail)
        await _safe_send(adapter, channel, inbound, detail)
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("渠道 #%s 启动运行失败", channel_id)
        detail = "工作流启动失败，请稍后重试。"
        _touch_message(message_row_id, status=MESSAGE_FAILED, error=str(exc))
        await _safe_send(adapter, channel, inbound, detail)
        return

    _touch_message(message_row_id, status=MESSAGE_RUNNING, run_id=handle.run_id)
    timeout = int(getattr(settings, "GENERIC_CHANNEL_REPLY_TIMEOUT_SECONDS", 300) or 300)
    streaming = bool(adapter.capabilities.streaming and plan.mode == "stream")
    streamed = ""
    if streaming:
        streamed, timed_out = await _consume_stream(
            adapter, channel, inbound, handle, plan, timeout=timeout
        )
    else:
        timed_out = False
        try:
            await asyncio.wait_for(handle.finished.wait(), timeout=max(1, timeout))
        except asyncio.TimeoutError:
            timed_out = True
            handle.stop()

    if timed_out:
        detail = f"处理超时（超过 {timeout} 秒），已停止本次运行。"
        final = f"{streamed}\n\n（{detail}）" if streamed else detail
        await _safe_send(adapter, channel, inbound, final)
        _touch_message(message_row_id, status=MESSAGE_FAILED, reply_text=final, error=detail)
        return

    try:
        with SessionLocal() as db:  # type: ignore[call-arg]
            payload = app_service.load_run_payload(
                db,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
                app_id=app_id,
                run_id=int(handle.run_id),
            )
    except Exception as exc:  # noqa: BLE001
        log.exception("渠道 #%s 读取运行结果失败", channel_id)
        detail = "读取运行结果失败，请稍后重试。"
        _touch_message(message_row_id, status=MESSAGE_FAILED, error=str(exc))
        await _safe_send(adapter, channel, inbound, detail)
        return

    status = str(payload.get("status") or "")
    outputs = payload.get("outputs") or {}
    if status != "succeeded":
        detail = str(payload.get("error_message") or "运行失败，请稍后重试。")
        _touch_message(message_row_id, status=MESSAGE_FAILED, error=detail)
        await _safe_send(adapter, channel, inbound, detail)
        return

    reply = conversation_service.answer_text_from_outputs(outputs)
    if not reply:
        reply = streamed or "处理已完成，但工作流没有返回文本结果。"
    sent = await _safe_send(adapter, channel, inbound, reply)
    _touch_message(
        message_row_id,
        status=MESSAGE_REPLIED if sent else MESSAGE_FAILED,
        reply_text=reply,
        error=None if sent else "回复平台失败",
    )


async def _consume_stream(
    adapter, channel, inbound, handle, plan, *, timeout: int
) -> tuple[str, bool]:
    """消费引擎的增量事件并逐帧下发，返回 (累积文本, 是否超时)。

    平台侧（企业微信）要求每一帧都是**全量快照**，所以这里累积后整段发送；
    与公开 API 的 SSE 不同，那里给的是增量、由前端自己拼接。
    """
    buffer = ""
    selector = AnswerStreamSelector(
        candidates=getattr(plan, "stream_candidates", None),
        fixed_node_id=getattr(plan, "stream_node_id", None),
    )
    deadline = time.monotonic() + max(1, timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            handle.stop()
            return buffer, True
        try:
            event = await asyncio.wait_for(
                handle.queue.get(), timeout=min(15.0, remaining)
            )
        except asyncio.TimeoutError:
            continue
        if event.type == "answer":
            accepted = selector.accept(event)
            if accepted is None:
                continue
            _, chunk, _ = accepted
            if chunk:
                buffer += chunk
                try:
                    await adapter.send_stream_update(
                        channel, inbound, _clip(buffer), finished=False
                    )
                except Exception:  # noqa: BLE001 - 单帧失败不终止运行
                    log.warning("渠道 #%s 流式下发失败", channel.id)
        elif event.type in _TERMINAL_EVENTS:
            # 事件先到、落库后完成：等 finished 再退出，否则读不到运行结果。
            await handle.finished.wait()
            return buffer, False


async def handle_connection_message(channel_id: int, inbound: InboundMessage) -> None:
    """长连接型渠道的入站入口：去重 → 占位 → 运行 → 回复。

    与 webhook 路径的唯一区别是「谁来驱动」：这里没有 HTTP 请求，
    由连接体在自己的任务里直接调用。
    """
    with SessionLocal() as db:  # type: ignore[call-arg]
        channel = db.get(WfAppChannel, int(channel_id))
        if channel is None or not channel.is_enabled:
            return
        adapter = registry.get_adapter(channel.channel_type)
        if adapter is None:
            return
        row_id = claim_message(db, channel, inbound)
    if row_id is None:
        return
    try:
        await adapter.on_inbound(channel, inbound)
    except Exception:  # noqa: BLE001 - 占位失败不影响正式回复
        log.warning("渠道 #%s 占位发送失败", channel_id)
    await run_and_reply(int(channel_id), row_id, inbound)
