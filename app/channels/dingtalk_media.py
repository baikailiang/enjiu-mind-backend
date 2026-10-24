"""钉钉媒体下载与互动卡片操作。

这些函数会访问钉钉 OpenAPI 或执行同步 SDK 调用，worker 统一通过
`asyncio.to_thread` 调用；这里不持有任务状态。
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from io import BytesIO
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from app.channels.dingtalk_format import adapt_markdown
from app.core.config import settings
from app.core.workflow_engine.executors.http import _guard_private_host
from app.db.session import SessionLocal
from app.models.dingtalk_channel import WfAppDingTalkChannel
from app.services import workflow_app_service as app_service
from app.services import workflow_input_service as assets

log = logging.getLogger("app.channels.dingtalk.media")

_CARD_INITIAL = "正在处理…\n\n> 工作流正在运行，结果会持续更新。"


def _truncate(text: str) -> str:
    value = str(text or "")
    max_chars = int(settings.DINGTALK_MAX_REPLY_CHARS or 15000)
    if len(value) <= max_chars:
        return value
    suffix = "\n\n（内容过长，已截断）"
    return value[: max(0, max_chars - len(suffix))] + suffix


def _filename_from_header(value: str) -> str:
    if not value:
        return ""
    match = re.search(r"filename\*=UTF-8''([^;]+)", value, re.IGNORECASE)
    if match is None:
        match = re.search(r'filename="?([^";]+)"?', value, re.IGNORECASE)
    return unquote(match.group(1)).strip() if match else ""


def _image_filename(message_id: str, index: int, data: bytes, content_type: str) -> str:
    ext = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/webp": ".webp",
    }.get(content_type)
    if ext is None:
        try:
            from PIL import Image

            fmt = str(Image.open(BytesIO(data)).format or "").upper()
            ext = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(fmt)
        except Exception:  # noqa: BLE001
            ext = None
    return f"dingtalk-{message_id}-{index}{ext or '.png'}"


async def download_media(
    client, attachment, message_id: str
) -> tuple[bytes, str, str]:
    if client is None:
        raise RuntimeError("钉钉客户端不可用，无法下载媒体")
    token = await asyncio.to_thread(client.get_access_token)
    if not token:
        raise RuntimeError("无法获取钉钉 access token，无法下载媒体")
    credential = getattr(client, "credential", None)
    robot_code = str(getattr(credential, "client_id", "") or "")
    headers = {
        "Content-Type": "application/json",
        "x-acs-dingtalk-access-token": str(token),
    }
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as http:
        meta = await http.post(
            "https://api.dingtalk.com/v1.0/robot/messageFiles/download",
            headers=headers,
            json={"robotCode": robot_code, "downloadCode": attachment.download_code},
        )
        try:
            payload = meta.json()
        except ValueError:
            payload = {}
        code = payload.get("code") or payload.get("errcode")
        api_message = str(payload.get("message") or payload.get("errmsg") or "")[:200]
        url = str(payload.get("downloadUrl") or payload.get("downloadURL") or "").strip()
        parsed = urlparse(url)
        if meta.status_code >= 400:
            log.warning(
                "钉钉媒体下载元数据失败：status=%s code=%s message=%s robot_code_present=%s",
                meta.status_code,
                code,
                api_message,
                bool(robot_code),
            )
            raise RuntimeError(f"钉钉媒体下载失败（HTTP {meta.status_code}）")
        log.info(
            "钉钉媒体临时地址：status=%s has_url=%s scheme=%s host=%s code=%s message=%s",
            meta.status_code,
            bool(url),
            parsed.scheme,
            parsed.hostname or "",
            code,
            api_message,
        )
        # 钉钉官方返回的临时下载链接可能是 http（带签名与有效期）；
        # 仅在该临时链接上允许 http/https，仍保留私网拦截、超时与大小限制。
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            log.warning(
                "钉钉媒体临时地址不可用：scheme=%s host=%s code=%s message=%s",
                parsed.scheme,
                parsed.hostname or "",
                code,
                api_message,
            )
            raise RuntimeError("钉钉没有返回安全的媒体下载地址")
        if parsed.scheme == "http":
            log.info("钉钉媒体临时地址使用 HTTP（按临时链接规则允许）：host=%s", parsed.hostname)
        try:
            await _guard_private_host(url)
        except ValueError as exc:
            raise RuntimeError(f"钉钉媒体下载地址被安全策略拒绝：{exc}") from exc
        max_bytes = assets.max_bytes_for_kind(attachment.kind)
        chunks: list[bytes] = []
        total = 0
        content_type = ""
        header_name = ""
        async with http.stream("GET", url) as response:
            if response.status_code >= 400:
                log.warning(
                    "钉钉媒体内容下载失败：status=%s host=%s",
                    response.status_code,
                    parsed.hostname,
                )
                raise RuntimeError(f"钉钉媒体下载失败（HTTP {response.status_code}）")
            content_type = (
                response.headers.get("content-type") or ""
            ).split(";")[0].strip().lower()
            header_name = _filename_from_header(
                response.headers.get("content-disposition") or ""
            )
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError(f"文件超过上限 {max_bytes // 1024 // 1024}MB")
                chunks.append(chunk)
    if not chunks:
        raise RuntimeError("钉钉媒体内容为空")
    return b"".join(chunks), content_type, header_name


def _store_media(incoming, attachment, data: bytes, *, filename: str) -> str:
    with SessionLocal() as db:  # type: ignore[call-arg]
        channel = db.get(WfAppDingTalkChannel, incoming.channel_id)
        if channel is None:
            raise RuntimeError("渠道已删除")
        return app_service.store_channel_media(
            db,
            channel=channel,
            kind=attachment.kind,
            filename=filename,
            data=data,
        )


async def prepare_channel_media(
    incoming,
    message,
    attachments: list,
    client,
) -> dict[str, Any]:
    images = [item for item in attachments if item.kind == "image"]
    documents = [item for item in attachments if item.kind == "document"]
    if images and not incoming.image_field:
        raise ValueError("这个应用没有配置图片输入，请联系管理员在钉钉接入里映射图片参数。")
    if documents and not incoming.document_field:
        raise ValueError("这个应用没有配置文件输入，请联系管理员在钉钉接入里映射文件参数。")
    if len(images) > 4:
        raise ValueError("一条消息最多接收 4 张图片，请分批发送。")
    if len(documents) > 1:
        raise ValueError("一条消息只能接收一个文件。")

    message_id = str(getattr(message, "message_id", "") or "file")[:32]
    extra: dict[str, Any] = {}
    if images:
        refs: list[str] = []
        for index, attachment in enumerate(images, start=1):
            data, content_type, _ = await download_media(client, attachment, message_id)
            filename = _image_filename(message_id, index, data, content_type)
            refs.append(
                await asyncio.to_thread(
                    _store_media, incoming, attachment, data, filename=filename
                )
            )
        extra[incoming.image_field] = refs[0] if len(refs) == 1 else refs
    if documents:
        attachment = documents[0]
        data, _, header_name = await download_media(client, attachment, message_id)
        filename = attachment.filename or header_name or f"dingtalk-{message_id}.bin"
        ref = await asyncio.to_thread(
            _store_media, incoming, attachment, data, filename=filename
        )
        extra[incoming.document_field] = ref
    return extra


_AI_CARD_CONTENT_KEY = "msgContent"


@dataclass
class DingTalkCard:
    client: Any
    card_id: str
    title: str


async def create_card(client, message, title: str, markdown: str) -> Any:
    safe_title = str(title or "工作流应用")[:64]
    if client is None:
        log.warning("钉钉 AI 卡片未创建：title=%s reason=client_missing", safe_title)
        return None

    log.info("开始创建钉钉 AI 卡片：title=%s", safe_title)

    def _run():
        from dingtalk_stream.card_instance import AIMarkdownCardInstance

        instance = AIMarkdownCardInstance(client, message)
        instance.set_title_and_logo(safe_title, "")
        instance.ai_start()
        card_id = str(getattr(instance, "card_instance_id", "") or "")
        if not card_id:
            log.warning(
                "钉钉 AI 卡片创建失败：title=%s reason=empty_card_instance_id",
                safe_title,
            )
            return None
        # 先推一帧占位内容，让卡片进入「输入中」状态。
        if markdown:
            instance.ai_streaming(_truncate(adapt_markdown(markdown)))
        log.info(
            "钉钉 AI 卡片创建成功：card_id=%s… title=%s",
            card_id[:8],
            safe_title,
        )
        return DingTalkCard(client=client, card_id=card_id, title=safe_title)

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001 - 卡片发送失败回退普通消息
        log.warning("发送钉钉 AI 卡片失败：title=%s error=%s", safe_title, exc)
        return None


async def update_card(
    card: Any,
    markdown: str,
    *,
    finalize: bool = False,
    error: bool = False,
) -> None:
    if card is None:
        raise RuntimeError("卡片不存在")
    card_id = str(getattr(card, "card_id", "") or "")
    token = await asyncio.to_thread(card.client.get_access_token)
    if not token:
        log.warning("钉钉 AI 卡片更新失败：card_id=%s… reason=access_token_missing", card_id[:8])
        raise RuntimeError("无法获取钉钉 access token，卡片更新失败")
    content = _truncate(adapt_markdown(markdown))
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            response = await http.put(
                "https://api.dingtalk.com/v1.0/card/streaming",
                headers={
                    "Content-Type": "application/json",
                    "x-acs-dingtalk-access-token": str(token),
                },
                json={
                    "outTrackId": card.card_id,
                    "guid": str(uuid.uuid4()),
                    "key": _AI_CARD_CONTENT_KEY,
                    "content": content,
                    "isFull": True,
                    "isFinalize": bool(finalize),
                    "isError": bool(error),
                },
            )
    except httpx.HTTPError as exc:
        log.warning(
            "钉钉 AI 卡片更新请求失败：card_id=%s… error=%s",
            card_id[:8],
            exc,
        )
        raise RuntimeError("钉钉卡片更新失败，请检查服务器网络") from exc
    if response.status_code >= 400:
        try:
            error_payload = response.json()
        except ValueError:
            error_payload = {}
        log.warning(
            "钉钉 AI 卡片更新失败：card_id=%s… status=%s code=%s message=%s",
            card_id[:8],
            response.status_code,
            error_payload.get("code", error_payload.get("errcode")),
            str(error_payload.get("message") or error_payload.get("errmsg") or "")[:200],
        )
        raise RuntimeError(f"钉钉卡片更新失败（HTTP {response.status_code}）")
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if payload.get("success") is False or payload.get("result") is False:
        message = str(payload.get("message") or payload.get("errmsg") or "")[:200]
        log.warning(
            "钉钉 AI 卡片更新被拒绝：card_id=%s… message=%s",
            card_id[:8],
            message,
        )
        raise RuntimeError(f"钉钉卡片更新失败（{message or 'result=false'}）")
    log.info(
        "钉钉 AI 卡片更新成功：card_id=%s… chars=%s finalize=%s error=%s",
        card_id[:8],
        len(content),
        bool(finalize),
        bool(error),
    )


def initial_card_text() -> str:
    return _CARD_INITIAL
