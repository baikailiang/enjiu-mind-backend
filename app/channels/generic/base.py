"""通用渠道适配器协议。

一个适配器 = 一个平台的接入实现。新增平台时只需要：

1. 继承 `BaseChannelAdapter`，声明 `channel_type` / `display_name` / `capabilities`；
2. 实现 `parse_inbound`（把平台请求体解析成统一的 `InboundMessage`）；
3. 实现 `send_reply`（把文本回给平台）；
4. 在 `app/channels/generic/adapters/__init__.py` 里注册。

运行链路（运行工作流、会话记忆、日限额、幂等）全部由
`app/services/app_channel_service.py` 统一负责，适配器不要重复实现。

两条硬约束来自平台，适配器必须自己处理：

- **立刻应答**：公众号等平台要求 5 秒内返回，`parse_inbound` 只做解析，
  实际运行放到后台任务（见 service 层），不要在 `parse_inbound` 里等模型结果。
- **重复投递**：平台会重试。幂等由 service 层用 `(channel_id, external_message_id)`
  唯一键保证，适配器只需给出稳定的 `external_message_id`。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional, Protocol

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response


@dataclass(frozen=True)
class InboundMedia:
    """一个已下载到内存的附件。"""

    filename: str
    content: bytes


@dataclass
class InboundMessage:
    """平台消息解析后的统一形态。"""

    #: 平台侧消息 ID，必须稳定（重复投递时相同），用于幂等。
    external_message_id: str
    #: 会话隔离键：同一键共享多轮记忆。建议由平台会话 ID + 发送者 ID 组成。
    conversation_key: str
    sender_id: str
    text: str = ""
    sender_name: str = ""
    images: list[InboundMedia] = field(default_factory=list)
    documents: list[InboundMedia] = field(default_factory=list)
    #: 原始事件，仅用于排错，不入库。
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChannelCapabilities:
    """平台能力声明。面板据此决定允许配置哪些输入映射与回复格式。"""

    inbound_text: bool = True
    inbound_image: bool = False
    inbound_document: bool = False
    reply_text: bool = True
    reply_markdown: bool = False
    #: 是否支持边生成边更新（钉钉/飞书那种流式卡片）
    streaming: bool = False
    group_chat: bool = False
    #: 能否在被动回复之外主动推送（受平台窗口限制）
    push: bool = False
    #: True=平台回调到本服务；False=本服务主动建长连接（由 worker 托管）
    webhook: bool = True
    #: 平台要求的「已收到」应答体，默认 success
    ack_body: str = "success"


class BaseConnector(Protocol):
    """长连接型渠道的运行体（由 worker 托管）。"""

    async def run(self) -> None:
        """建立连接并持续收发，直到 `stop()` 或不可恢复的错误。"""
        ...

    async def stop(self) -> None:
        """优雅退出。"""
        ...


class BaseChannelAdapter:
    """适配器基类：给出各项默认实现，子类只覆盖需要的部分。"""

    channel_type: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    capabilities: ClassVar[ChannelCapabilities] = ChannelCapabilities()

    def validate_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """校验并规范化平台配置（凭据等）。抛 ValueError 表示配置非法。

        返回的 dict 会被整体加密后落库；管理接口只回掩码。
        """
        if not isinstance(config, dict):
            raise ValueError("配置必须是对象")
        return dict(config)

    async def verify_webhook(
        self, channel, request: Request
    ) -> Optional[Response]:
        """处理平台侧的地址验证（如公众号的 GET echostr）。

        返回 None 表示不是验证请求，继续走 `parse_inbound`。
        """
        return None

    async def parse_inbound(
        self, channel, request: Request
    ) -> Optional[list[InboundMessage]]:
        """把一次回调解析成 0..N 条消息；返回 None / 空列表表示无需处理。

        这里**不能**等模型结果：公众号等平台只给 5 秒。
        """
        raise NotImplementedError

    async def send_reply(
        self, channel, message: InboundMessage, text: str
    ) -> None:
        """把最终文本回给平台（被动回复 / 客服消息 / 卡片更新由适配器决定）。"""
        raise NotImplementedError

    async def on_inbound(self, channel, message: InboundMessage) -> None:
        """消息被受理（去重通过）后、运行工作流之前的即时动作。

        典型用途：发一条「正在处理」占位，让用户知道消息已收到。
        """
        return None

    async def send_stream_update(
        self, channel, message: InboundMessage, text: str, *, finished: bool
    ) -> None:
        """流式更新（可选能力，`capabilities.streaming=True` 时才会被调用）。

        默认实现退化为只在结束时发一次普通回复。
        """
        if finished:
            await self.send_reply(channel, message, text)

    def create_connector(
        self, channel, config: dict, *, on_message, on_status
    ) -> BaseConnector:
        """长连接型适配器实现：返回一个可被 worker 托管的连接体。"""
        raise NotImplementedError("该适配器不是长连接型渠道")

    def ack_response(self) -> Response:
        """平台要求的「已收到」响应。"""
        return PlainTextResponse(self.capabilities.ack_body)
