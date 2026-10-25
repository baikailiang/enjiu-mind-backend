"""通用渠道接入的请求 / 返回契约。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

ReplyFormat = Literal["text", "markdown", "card"]


class ChannelTypeOut(BaseModel):
    channel_type: str
    display_name: str
    capabilities: dict[str, Any] = Field(default_factory=dict)


class GenericChannelCreate(BaseModel):
    channel_type: str = Field(min_length=1, max_length=32)
    display_name: str = Field(min_length=1, max_length=64)
    #: 平台配置（凭据等）。整体加密落库，接口只回掩码。
    config: dict[str, Any] = Field(default_factory=dict)
    #: 接收文本 / 图片 / 文件的工作流输入参数名。
    input_field: Optional[str] = Field(default=None, max_length=64)
    image_field: Optional[str] = Field(default=None, max_length=64)
    document_field: Optional[str] = Field(default=None, max_length=64)
    reply_format: ReplyFormat = "text"
    is_enabled: bool = True


class GenericChannelUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=64)
    #: 传了就整体替换（并重新计算指纹）；不传表示不改。
    config: Optional[dict[str, Any]] = None
    #: 传空字符串表示清空该映射。
    input_field: Optional[str] = Field(default=None, max_length=64)
    image_field: Optional[str] = Field(default=None, max_length=64)
    document_field: Optional[str] = Field(default=None, max_length=64)
    reply_format: Optional[ReplyFormat] = None
    is_enabled: Optional[bool] = None


class GenericChannelOut(BaseModel):
    id: int
    app_id: int
    channel_type: str
    display_name: str
    #: 适配器的中文名；适配器未安装时退化为 channel_type。
    channel_label: str
    #: 平台能力；适配器未安装时为 None。
    capabilities: Optional[dict[str, Any]] = None
    config_masked: dict[str, Any] = Field(default_factory=dict)
    input_field: str = ""
    image_field: Optional[str] = None
    document_field: Optional[str] = None
    reply_format: ReplyFormat = "text"
    is_enabled: bool = False
    #: pending / connecting / connected / error / disabled
    status: str = "pending"
    last_error: Optional[str] = None
    last_connected_at: Optional[datetime] = None
    last_message_at: Optional[datetime] = None
    worker_heartbeat_at: Optional[datetime] = None
    #: webhook 型渠道的回调路径（面板自行拼上 origin）；长连接型为 None。
    callback_path: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class GenericChannelMessageOut(BaseModel):
    id: int
    channel_id: int
    app_id: int
    external_message_id: str
    conversation_key: str = ""
    sender_id: str = ""
    sender_name: str = ""
    message_type: str = "text"
    content: str = ""
    run_id: Optional[int] = None
    status: str = "received"
    reply_text: Optional[str] = None
    error_message: Optional[str] = None
    created_at: datetime
