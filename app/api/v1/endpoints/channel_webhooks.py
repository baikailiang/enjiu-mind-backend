"""通用渠道的平台回调入口（无需登录）。

平台侧只认一个 URL：`/api/v1/channels/{channel_type}/{channel_id}/callback`。
`{channel_id}` 是我们自己的渠道行 ID，不是平台侧的 ID——这样同一个平台可以同时
接入多个账号，也不需要在回调里再解一次凭据。

**5 秒约束**：公众号等平台要求立刻应答，因此这里只做「验签 → 解析 → claim（去重）
→ 挂后台任务 → 返回 ack」，运行工作流放到 `run_and_reply` 里。
Starlette 会先把响应发出去再执行后台任务，所以平台侧的时限不受工作流耗时影响。
"""
from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.channels.generic import registry
from app.channels.generic.base import BaseChannelAdapter
from app.models.app_channel import WfAppChannel
from app.services import app_channel_service as channel_service

router = APIRouter(prefix="/channels", tags=["渠道回调"])

DbDep = Annotated[Session, Depends(get_db)]
log = logging.getLogger(__name__)


def _resolve(db: Session, channel_type: str, channel_id: int) -> WfAppChannel:
    channel = db.get(WfAppChannel, int(channel_id))
    # 类型不匹配也按「不存在」处理，避免暴露其他渠道的 ID。
    if channel is None or channel.channel_type != str(channel_type or "").strip():
        raise HTTPException(status_code=404, detail="渠道不存在")
    return channel


def _adapter(channel_type: str) -> BaseChannelAdapter:
    adapter = registry.get_adapter(channel_type)
    if adapter is None:
        raise HTTPException(status_code=404, detail="该渠道类型未安装适配器")
    if not adapter.capabilities.webhook:
        # 长连接型渠道（企业微信机器人等）由 worker 直接收发，不接受 HTTP 回调。
        raise HTTPException(status_code=404, detail="该渠道类型不使用 HTTP 回调")
    return adapter


@router.get(
    "/{channel_type}/{channel_id}/callback",
    summary="渠道回调 · 地址验证",
    response_class=PlainTextResponse,
)
async def verify_callback(
    channel_type: str,
    channel_id: int,
    request: Request,
    db: DbDep,
) -> Response:
    channel = _resolve(db, channel_type, channel_id)
    adapter = _adapter(channel.channel_type)
    return await adapter.verify_webhook(channel, request) or PlainTextResponse("")


@router.post(
    "/{channel_type}/{channel_id}/callback",
    summary="渠道回调 · 接收消息",
)
async def receive_callback(
    channel_type: str,
    channel_id: int,
    request: Request,
    background: BackgroundTasks,
    db: DbDep,
) -> Response:
    channel = _resolve(db, channel_type, channel_id)
    adapter = _adapter(channel.channel_type)

    # 停用的渠道什么都不做，但仍要回 ack，否则平台会持续重试。
    if not channel.is_enabled:
        return adapter.ack_response()

    messages = await adapter.parse_inbound(channel, request)
    if not messages:
        return adapter.ack_response()

    for inbound in messages:
        row_id = channel_service.claim_message(db, channel, inbound)
        if row_id is None:
            log.info(
                "渠道 #%s 收到重复消息 %s，已忽略", channel.id, inbound.external_message_id
            )
            continue
        background.add_task(channel_service.run_and_reply, int(channel.id), row_id, inbound)

    return adapter.ack_response()
