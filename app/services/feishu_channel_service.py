"""飞书 Channel 机器人渠道：配置校验、密钥脱敏与管理端操作。

通道进程（`app.channels.feishu_worker`）直接读库；这里的函数只负责
「管理员如何安全地配置」以及「一条飞书消息如何变成工作流输入」。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import settings
from app.core.secret_box import SecretDecryptError, decrypt_secret, encrypt_secret, mask_secret
from app.models.feishu_channel import (
    REPLY_FORMAT_CARD,
    REPLY_FORMAT_MARKDOWN,
    REPLY_FORMAT_TEXT,
    STATUS_CONNECTED,
    STATUS_CONNECTING,
    STATUS_PENDING,
    WfAppFeishuChannel,
    WfFeishuMessage,
)
from app.services import workflow_app_service as app_service

_REPLY_FORMATS = {REPLY_FORMAT_TEXT, REPLY_FORMAT_MARKDOWN, REPLY_FORMAT_CARD}
_ACTIVE_STATUSES = {STATUS_CONNECTING, STATUS_CONNECTED}
_TENANT_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"


def get_channel(db, tenant_id: int, app_id: int) -> Optional[WfAppFeishuChannel]:
    return db.scalar(
        select(WfAppFeishuChannel).where(
            WfAppFeishuChannel.tenant_id == int(tenant_id),
            WfAppFeishuChannel.app_id == int(app_id),
        )
    )


def _string_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [field for field in fields if field.get("type") == "string"]


def pick_input_field(
    fields: list[dict[str, Any]],
    requested: Optional[str],
    *,
    allow_empty: bool = False,
) -> str:
    text_fields = _string_fields(fields)
    names = [field["name"] for field in text_fields]
    if requested is not None:
        # "" 表示调用方明确选择“不使用文本输入”；None 才自动匹配。
        name = str(requested).strip()
        if not name:
            if allow_empty:
                return ""
            raise HTTPException(
                status_code=400,
                detail="请选择文本输入参数，或配置图片/文件输入",
            )
        if name not in names:
            raise HTTPException(
                status_code=400,
                detail=f"输入参数 {name} 不是工作流的文本参数，可选：{'、'.join(names)}",
            )
        return name
    if not names:
        if allow_empty:
            return ""
        raise HTTPException(
            status_code=400,
            detail="工作流没有文本输入参数，请至少配置图片或文件输入",
        )
    if len(names) == 1:
        return names[0]
    for candidate in ("query", "question", "input", "text", "content", "message"):
        if candidate in names:
            return candidate
    raise HTTPException(
        status_code=400,
        detail=f"工作流有多个文本输入参数，请指定接收飞书消息的那一个：{'、'.join(names)}",
    )


def _auto_media_field(fields: list[dict[str, Any]], expected_type: str) -> str:
    """只有一个同类参数、或只有一个必填同类参数时自动选中它。"""
    candidates = [field for field in fields if field.get("type") == expected_type]
    if len(candidates) == 1:
        return str(candidates[0]["name"])
    required = [field for field in candidates if field.get("required")]
    if len(required) == 1:
        return str(required[0]["name"])
    return ""


def _resolve_media_field(
    fields: list[dict[str, Any]],
    requested: Optional[str],
    expected_type: str,
    label: str,
) -> str:
    name = str(requested or "").strip()
    if not name:
        return ""
    match = next((field for field in fields if field["name"] == name), None)
    if match is None:
        raise HTTPException(status_code=400, detail=f"{label}参数 {name} 不存在")
    if match.get("type") != expected_type:
        raise HTTPException(
            status_code=400,
            detail=f"{label}参数 {name} 的类型必须是 {expected_type}",
        )
    return name


def _validate_other_required(
    fields: list[dict[str, Any]], mapped: set[str]
) -> None:
    blocked: list[str] = []
    for field in fields:
        name = field["name"]
        if name in mapped:
            continue
        if not field.get("required"):
            continue
        if field.get("type") in ("document", "image") or field.get("default") is None:
            blocked.append(name)
    if blocked:
        raise HTTPException(
            status_code=400,
            detail=(
                "这些必填参数没有映射到飞书消息："
                + "、".join(blocked)
                + "。请在飞书配置里映射对应参数，或给它们设置默认值"
            ),
        )


def _normalize_app_id(value: str) -> str:
    app_id = str(value or "").strip()
    if not app_id:
        raise HTTPException(status_code=400, detail="App ID 不能为空")
    if len(app_id) > 128:
        raise HTTPException(status_code=400, detail="App ID 过长")
    return app_id


def upsert_channel(
    db,
    *,
    tenant_id: int,
    app_id: int,
    user_id: int,
    feishu_app_id: str,
    feishu_app_secret: Optional[str],
    input_field: Optional[str],
    reply_format: str,
    is_enabled: bool,
    image_field: Optional[str] = None,
    document_field: Optional[str] = None,
) -> WfAppFeishuChannel:
    app = app_service.get_app(db, tenant_id, app_id)
    if not app.is_enabled:
        raise HTTPException(status_code=409, detail="应用已停用，请先启用应用再配置飞书")
    if reply_format not in _REPLY_FORMATS:
        raise HTTPException(
            status_code=400, detail="回复格式只能是 text、markdown 或 card"
        )

    fields = app_service.input_fields(db, app)
    # None = 调用方没传，按参数自动匹配；"" = 明确不使用该类输入。
    requested_image = image_field
    if requested_image is None:
        requested_image = _auto_media_field(fields, "image")
    requested_document = document_field
    if requested_document is None:
        requested_document = _auto_media_field(fields, "document")
    resolved_image = _resolve_media_field(fields, requested_image, "image", "图片输入")
    resolved_document = _resolve_media_field(
        fields, requested_document, "document", "文件输入"
    )
    resolved_input = pick_input_field(
        fields, input_field, allow_empty=bool(resolved_image or resolved_document)
    )
    mapped = {name for name in (resolved_input, resolved_image, resolved_document) if name}
    if not mapped:
        raise HTTPException(
            status_code=400,
            detail="至少需要配置一个文本、图片或文件输入参数",
        )
    if len(mapped) != sum(
        1 for name in (resolved_input, resolved_image, resolved_document) if name
    ):
        raise HTTPException(status_code=400, detail="同一个参数不能被重复映射")
    _validate_other_required(fields, mapped)

    normalized_app_id = _normalize_app_id(feishu_app_id)
    channel = get_channel(db, tenant_id, app_id)
    duplicate = db.scalar(
        select(WfAppFeishuChannel.id).where(
            WfAppFeishuChannel.tenant_id == int(tenant_id),
            WfAppFeishuChannel.feishu_app_id == normalized_app_id,
            WfAppFeishuChannel.app_id != int(app_id),
        )
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail="这个 App ID 已绑定到其他应用，请先解除原绑定",
        )

    secret = str(feishu_app_secret or "").strip()
    credentials_changed = False
    if channel is None:
        if not secret:
            raise HTTPException(status_code=400, detail="App Secret 不能为空")
        channel = WfAppFeishuChannel(
            tenant_id=int(tenant_id),
            app_id=int(app_id),
            feishu_app_id=normalized_app_id,
            feishu_app_secret_encrypted=encrypt_secret(secret),
            input_field=resolved_input,
            image_field=resolved_image or None,
            document_field=resolved_document or None,
            reply_format=reply_format,
            is_enabled=bool(is_enabled),
            status=STATUS_PENDING,
            created_by=int(user_id),
        )
        db.add(channel)
    else:
        credentials_changed = channel.feishu_app_id != normalized_app_id or bool(secret)
        if channel.feishu_app_id != normalized_app_id and not secret:
            raise HTTPException(
                status_code=400,
                detail="更换 App ID 时必须同时填写新的 App Secret",
            )
        channel.feishu_app_id = normalized_app_id
        if secret:
            channel.feishu_app_secret_encrypted = encrypt_secret(secret)
        channel.input_field = resolved_input
        channel.image_field = resolved_image or None
        channel.document_field = resolved_document or None
        channel.reply_format = reply_format
        channel.is_enabled = bool(is_enabled)
        if credentials_changed:
            # 长连接已经用旧凭据建好；进程不重启会一直跑旧机器人。
            channel.status = STATUS_PENDING
            channel.worker_heartbeat_at = None
            channel.last_error = "凭据已更新，请重启飞书通道进程"
        else:
            channel.last_error = None

    try:
        db.commit()
    except Exception as exc:  # noqa: BLE001 - 唯一约束冲突给管理员可读提示
        db.rollback()
        if "uq_wf_feishu_channel_feishu_app" in str(exc) or "Duplicate" in str(exc):
            raise HTTPException(
                status_code=409,
                detail="这个 App ID 已绑定到其他应用，请先解除原绑定",
            ) from exc
        raise
    db.refresh(channel)
    return channel


def delete_channel(db, *, tenant_id: int, app_id: int) -> None:
    channel = get_channel(db, tenant_id, app_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="飞书接入尚未配置")
    db.query(WfFeishuMessage).filter(WfFeishuMessage.channel_id == channel.id).delete(
        synchronize_session=False
    )
    db.delete(channel)
    db.commit()


def _effective_status(channel: WfAppFeishuChannel) -> str:
    if not channel.is_enabled:
        return "disabled"
    if channel.status in _ACTIVE_STATUSES:
        heartbeat = channel.worker_heartbeat_at
        if heartbeat is None:
            return "offline"
        age = datetime.now() - heartbeat
        if age > timedelta(seconds=int(settings.FEISHU_WORKER_STALE_SECONDS or 90)):
            return "offline"
    return channel.status


def channel_out(db, channel: Optional[WfAppFeishuChannel]) -> dict[str, Any]:
    if channel is None:
        return {
            "configured": False,
            "is_enabled": False,
            "feishu_app_id": None,
            "feishu_app_secret_masked": None,
            "input_field": None,
            "image_field": None,
            "document_field": None,
            "reply_format": REPLY_FORMAT_TEXT,
            "status": "not_configured",
            "last_error": None,
            "last_connected_at": None,
            "last_message_at": None,
            "worker_heartbeat_at": None,
        }
    masked = "****"
    try:
        masked = mask_secret(decrypt_secret(channel.feishu_app_secret_encrypted))
    except SecretDecryptError:
        # 密钥轮换后旧密文解不开；不回显任何字节，只提示重新保存。
        masked = "无法解密，请重新填写"
    return {
        "configured": True,
        "is_enabled": bool(channel.is_enabled),
        "feishu_app_id": channel.feishu_app_id,
        "feishu_app_secret_masked": masked,
        "input_field": channel.input_field,
        "image_field": channel.image_field,
        "document_field": channel.document_field,
        "reply_format": channel.reply_format,
        "status": _effective_status(channel),
        "last_error": channel.last_error,
        "last_connected_at": channel.last_connected_at,
        "last_message_at": channel.last_message_at,
        "worker_heartbeat_at": channel.worker_heartbeat_at,
    }


def verify_credentials(feishu_app_id: str, feishu_app_secret: str) -> dict[str, Any]:
    """向飞书换取一次 tenant access token，验证 App ID / Secret 是否可用。"""
    try:
        response = httpx.post(
            _TENANT_TOKEN_URL,
            json={"app_id": feishu_app_id, "app_secret": feishu_app_secret},
            timeout=10.0,
        )
    except httpx.HTTPError:
        return {"ok": False, "message": "无法连接飞书开放平台，请检查服务器网络"}
    if response.status_code == 200:
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if payload.get("code") in (0, None) and payload.get("tenant_access_token"):
            return {"ok": True, "message": "App ID 与 App Secret 有效"}
        message = str(payload.get("msg") or "").strip()
        return {
            "ok": False,
            "message": f"飞书未返回 tenant access token{('：' + message) if message else ''}",
        }
    if response.status_code in (400, 401, 403):
        return {"ok": False, "message": "App ID 或 App Secret 不正确"}
    return {
        "ok": False,
        "message": f"飞书开放平台返回 HTTP {response.status_code}，请稍后重试",
    }


def test_channel(db, *, tenant_id: int, app_id: int) -> dict[str, Any]:
    channel = get_channel(db, tenant_id, app_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="飞书接入尚未配置")
    try:
        secret = decrypt_secret(channel.feishu_app_secret_encrypted)
    except SecretDecryptError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return verify_credentials(channel.feishu_app_id, secret)


def list_messages(
    db, *, tenant_id: int, app_id: int, limit: int = 50
) -> list[WfFeishuMessage]:
    channel = get_channel(db, tenant_id, app_id)
    if channel is None:
        return []
    return list(
        db.scalars(
            select(WfFeishuMessage)
            .where(
                WfFeishuMessage.tenant_id == int(tenant_id),
                WfFeishuMessage.channel_id == channel.id,
            )
            .order_by(WfFeishuMessage.id.desc())
            .limit(min(max(int(limit), 1), 200))
        ).all()
    )
