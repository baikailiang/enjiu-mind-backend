"""应用统一接入渠道视图。

当前平台已具备的渠道：公开分享页、嵌入页、公开 API、钉钉、飞书、企业微信。
数据都来自既有应用/渠道配置，不复制运行逻辑；后续接入新平台时在这里
增加一个渠道描述即可，前端按同一套结构展示。
"""
from __future__ import annotations

from typing import Any

from app.services import app_channel_service
from app.services import dingtalk_channel_service
from app.services import feishu_channel_service
from app.services import workflow_app_service as app_service


def _dingtalk_detail(ding: dict[str, Any]) -> str:
    if not ding.get("configured"):
        return "未配置"
    if not ding.get("is_enabled"):
        return "已停用"
    status = str(ding.get("status") or "pending")
    if status == "connected":
        return "已连接"
    if status == "connecting":
        return "连接中"
    if status == "error":
        return str(ding.get("last_error") or "通道异常")
    if status == "offline":
        return "通道进程未运行"
    return "等待通道进程"


def _feishu_detail(feishu: dict[str, Any]) -> str:
    if not feishu.get("configured"):
        return "未配置"
    if not feishu.get("is_enabled"):
        return "已停用"
    status = str(feishu.get("status") or "pending")
    if status == "connected":
        return "已连接"
    if status == "connecting":
        return "连接中"
    if status == "error":
        return str(feishu.get("last_error") or "通道异常")
    if status == "offline":
        return "通道进程未运行"
    return "等待通道进程"


def list_channels(db, *, tenant_id: int, app_id: int) -> list[dict[str, Any]]:
    app = app_service.get_app(db, tenant_id, app_id)
    public_ready = app.access_mode == "token" and bool(app.access_token_hash)
    public_status = "ready" if public_ready else "not_configured"
    public_detail = "公开访问已开启" if public_ready else "仅组织内使用"
    ding = dingtalk_channel_service.channel_out(
        db, dingtalk_channel_service.get_channel(db, tenant_id, app.id)
    )
    feishu = feishu_channel_service.channel_out(
        db, feishu_channel_service.get_channel(db, tenant_id, app.id)
    )
    wecom = app_channel_service.summary_for_app(
        db, tenant_id=tenant_id, app_id=app.id
    )
    return [
        {
            "key": "share",
            "name": "分享链接",
            "enabled": public_ready,
            "status": public_status,
            "detail": public_detail,
        },
        {
            "key": "embed",
            "name": "嵌入页",
            "enabled": public_ready,
            "status": public_status,
            "detail": public_detail,
        },
        {
            "key": "api",
            "name": "公开 API",
            "enabled": public_ready,
            "status": public_status,
            "detail": public_detail,
        },
        {
            "key": "dingtalk",
            "name": "钉钉",
            "enabled": bool(ding.get("configured") and ding.get("is_enabled")),
            "status": str(ding.get("status") or "not_configured"),
            "detail": _dingtalk_detail(ding),
        },
        {
            "key": "feishu",
            "name": "飞书",
            "enabled": bool(feishu.get("configured") and feishu.get("is_enabled")),
            "status": str(feishu.get("status") or "not_configured"),
            "detail": _feishu_detail(feishu),
        },
        {
            "key": "wecom_bot",
            "name": "企业微信",
            "enabled": bool(wecom.get("is_enabled")),
            "status": str(wecom.get("status") or "not_configured"),
            "detail": str(wecom.get("detail") or "未配置"),
        },
    ]
