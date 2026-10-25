"""工作流应用的通用渠道接入。

钉钉、飞书各自有独立的表与常驻进程（长连接、卡片协议都是平台特有的）。后续
平台（企业微信、公众号、微信客服、QQ 等）共用这一张表，把平台差异收敛到
`app/channels/generic/` 下的适配器里：

- 凭据整体加密成一段 JSON 密文，接口只回掩码；
- 消息表用于幂等（同一条外部消息只运行一次）与管理员排错；
- 状态 / 心跳语义与钉钉、飞书保持一致，便于面板统一展示。

本表**不参与**钉钉、飞书的现有链路，两者仍走各自的表。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

REPLY_FORMAT_TEXT = "text"
REPLY_FORMAT_MARKDOWN = "markdown"
REPLY_FORMAT_CARD = "card"
REPLY_FORMATS = (REPLY_FORMAT_TEXT, REPLY_FORMAT_MARKDOWN, REPLY_FORMAT_CARD)

#: 与钉钉 / 飞书保持同一套状态词，面板不必区分来源。
STATUS_PENDING = "pending"
STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_ERROR = "error"
STATUS_DISABLED = "disabled"

MESSAGE_RECEIVED = "received"
MESSAGE_RUNNING = "running"
MESSAGE_REPLIED = "replied"
MESSAGE_FAILED = "failed"
MESSAGE_IGNORED = "ignored"


class WfAppChannel(Base):
    __tablename__ = "wf_app_channels"
    __table_args__ = (
        # 同一应用下允许同类型多渠道（例如两个公众号），靠名称区分。
        UniqueConstraint(
            "app_id", "channel_type", "display_name", name="uq_wf_app_channel_name"
        ),
        Index("ix_wf_app_channels_tenant", "tenant_id", "is_enabled"),
        Index("ix_wf_app_channels_app", "app_id", "is_enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流应用 ID")
    #: 适配器标识，如 wecom_bot / wechat_oa / wechat_kf / qq；由适配器注册表校验。
    channel_type: Mapped[str] = mapped_column(
        String(32), nullable=False, comment="渠道类型（适配器标识）"
    )
    display_name: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="渠道显示名，同一应用内唯一"
    )
    #: 整段 JSON 的 Fernet 密文（含 secret / token 等），不落明文。
    config_encrypted: Mapped[str] = mapped_column(
        Text, nullable=False, comment="渠道配置 JSON 密文"
    )
    #: 配置指纹（SHA-256）：变化后需要重建连接 / 提示重新验证。
    config_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default="", comment="配置指纹"
    )
    input_field: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default="", comment="接收文本的工作流输入参数名"
    )
    image_field: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="接收图片的工作流图片参数名"
    )
    document_field: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="接收文件的工作流文档参数名"
    )
    reply_format: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=REPLY_FORMAT_TEXT,
        server_default=REPLY_FORMAT_TEXT,
        comment="回复格式 text/markdown/card",
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1", comment="是否启用"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=STATUS_PENDING,
        server_default=STATUS_PENDING,
        comment="pending/connecting/connected/error/disabled",
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="最近一次错误")
    last_connected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="最近一次连接成功时间"
    )
    last_message_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="最近一条消息时间"
    )
    worker_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="连接型渠道的 worker 心跳"
    )
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, comment="创建人")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
        comment="更新时间",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<WfAppChannel id={self.id} type={self.channel_type!r} "
            f"app={self.app_id} name={self.display_name!r}>"
        )


class WfAppChannelMessage(Base):
    __tablename__ = "wf_app_channel_messages"
    __table_args__ = (
        UniqueConstraint(
            "channel_id", "external_message_id", name="uq_wf_app_channel_message"
        ),
        Index("ix_wf_app_channel_messages_channel", "channel_id", "created_at"),
        Index("ix_wf_app_channel_messages_app", "app_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    channel_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="渠道配置 ID")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流应用 ID")
    external_message_id: Mapped[str] = mapped_column(
        String(191), nullable=False, comment="平台侧消息 ID（幂等键）"
    )
    conversation_key: Mapped[str] = mapped_column(
        String(191), nullable=False, default="", server_default="", comment="会话隔离键"
    )
    sender_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default="", comment="发送人 ID"
    )
    sender_name: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default="", comment="发送人昵称"
    )
    message_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="text", server_default="text", comment="入站消息类型"
    )
    content: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="收到的文本"
    )
    run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, comment="工作流运行 ID")
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=MESSAGE_RECEIVED,
        server_default=MESSAGE_RECEIVED,
        comment="received/running/replied/failed/ignored",
    )
    reply_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="实际回复内容")
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="失败原因")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
        comment="更新时间",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<WfAppChannelMessage id={self.id} channel={self.channel_id} "
            f"ext={self.external_message_id!r}>"
        )
