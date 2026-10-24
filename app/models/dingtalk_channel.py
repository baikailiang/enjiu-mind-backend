"""工作流应用的钉钉 Stream 机器人接入。

一个应用最多绑定一个机器人；Client Secret 只保存密文，接口只返回脱敏值。
消息表用于幂等（同一条钉钉消息只运行一次）与管理员排错。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

REPLY_FORMAT_TEXT = "text"
REPLY_FORMAT_MARKDOWN = "markdown"
REPLY_FORMAT_CARD = "card"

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


class WfAppDingTalkChannel(Base):
    __tablename__ = "wf_app_dingtalk_channels"
    __table_args__ = (
        UniqueConstraint("app_id", name="uq_wf_dingtalk_channel_app"),
        # 同一个机器人只能被一个 Stream 连接消费；重复配置会互相挤掉连接。
        UniqueConstraint("tenant_id", "client_id", name="uq_wf_dingtalk_channel_client"),
        Index("ix_wf_dingtalk_channels_tenant", "tenant_id", "is_enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流应用 ID")
    client_id: Mapped[str] = mapped_column(String(128), nullable=False, comment="钉钉 Client ID / AppKey")
    #: Fernet 密文；密钥由 SECRET_KEY 派生，不落明文。
    client_secret_encrypted: Mapped[str] = mapped_column(Text, nullable=False, comment="Client Secret 密文")
    input_field: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", server_default="", comment="接收钉钉文本的工作流输入参数名"
    )
    image_field: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="接收钉钉图片的工作流图片参数名"
    )
    document_field: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="接收钉钉文件的工作流文档参数名"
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
        comment="通道进程状态 pending/connecting/connected/error/disabled/offline",
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="最近一次错误")
    last_connected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="最近一次连接时间"
    )
    last_message_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="最近一次收到消息时间"
    )
    worker_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="通道进程心跳（UTC）"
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
        return f"<WfAppDingTalkChannel id={self.id} app={self.app_id} client={self.client_id!r}>"


class WfDingTalkMessage(Base):
    __tablename__ = "wf_dingtalk_messages"
    __table_args__ = (
        UniqueConstraint("channel_id", "message_id", name="uq_wf_dingtalk_message"),
        Index("ix_wf_dingtalk_messages_channel", "channel_id", "created_at"),
        Index("ix_wf_dingtalk_messages_app", "app_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    channel_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="渠道配置 ID")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流应用 ID")
    message_id: Mapped[str] = mapped_column(String(128), nullable=False, comment="钉钉消息 ID")
    conversation_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="钉钉会话 ID"
    )
    conversation_type: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, comment="钉钉会话类型"
    )
    sender_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="发送人 ID")
    sender_staff_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="发送人 Staff ID"
    )
    sender_nick: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="发送人昵称")
    content: Mapped[str] = mapped_column(Text, nullable=False, default="", comment="收到的文本")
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
        return f"<WfDingTalkMessage id={self.id} channel={self.channel_id} status={self.status!r}>"
