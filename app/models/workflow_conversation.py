"""工作流应用的会话记忆。

会话按「应用 + 渠道 + 外部会话键」聚合；轮次保存每轮的用户内容与最终回答。
只有显式开启 `use_conversation_history` 的 LLM 节点会读取这些历史。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

CONVERSATION_STATUS_ACTIVE = "active"

TURN_STATUS_SUCCEEDED = "succeeded"
TURN_STATUS_FAILED = "failed"
TURN_STATUS_STOPPED = "stopped"


class WfAppConversation(Base):
    __tablename__ = "wf_app_conversations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "app_id", "channel", "external_key",
            name="uq_wf_app_conversation_key",
        ),
        Index("ix_wf_app_conversations_app", "tenant_id", "app_id", "updated_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流应用 ID")
    workflow_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="来源工作流 ID")
    channel: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="入口渠道 app/public/dingtalk/feishu"
    )
    #: 外部会话键的 SHA-256；不直接存 chat_id / 用户 ID，避免明文关联。
    external_key: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="外部会话键 SHA-256"
    )
    user_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="应用内会话的登录用户；渠道/公开会话为空"
    )
    title: Mapped[str] = mapped_column(
        String(200), nullable=False, default="", server_default="", comment="会话标题（预留）"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=CONVERSATION_STATUS_ACTIVE,
        server_default=CONVERSATION_STATUS_ACTIVE,
        comment="会话状态",
    )
    last_message_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="最近一轮时间"
    )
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
            f"<WfAppConversation id={self.id} app={self.app_id} "
            f"channel={self.channel!r}>"
        )


class WfAppConversationTurn(Base):
    __tablename__ = "wf_app_conversation_turns"
    __table_args__ = (
        UniqueConstraint("conversation_id", "run_id", name="uq_wf_app_conversation_turn_run"),
        Index("ix_wf_app_conversation_turns_conversation", "conversation_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流应用 ID")
    conversation_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="会话 ID")
    run_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流运行 ID")
    user_content: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="本轮用户内容"
    )
    assistant_content: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="本轮最终回答"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=TURN_STATUS_SUCCEEDED,
        server_default=TURN_STATUS_SUCCEEDED,
        comment="succeeded/failed/stopped",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<WfAppConversationTurn id={self.id} conversation={self.conversation_id} "
            f"run={self.run_id} status={self.status!r}>"
        )
