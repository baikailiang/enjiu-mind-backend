"""工作流应用的会话记忆。

会话按「应用 + 渠道 + 外部会话键」聚合；轮次保存每轮的用户内容与最终回答。
有 LLM 节点的工作流默认读取这些历史（节点级开关已移除）。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint, func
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
        UniqueConstraint("record_uid", name="uq_wf_app_conversation_turn_record_uid"),
        Index("ix_wf_app_conversation_turns_conversation", "conversation_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流应用 ID")
    conversation_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="会话 ID")
    run_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="工作流运行 ID")
    #: 对外的稳定记录 ID（UUID，MaxKB chat_record_id 的等价物）；
    #: re_chat 复用同一 record_uid 覆盖本轮，历史记录接口也按它定位。
    record_uid: Mapped[Optional[str]] = mapped_column(String(36), nullable=True, comment="对外稳定记录 ID")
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


class WfAppConversationShare(Base):
    """公开分享某段对话的只读链接。

    只保存 token 的 SHA-256；明文只在生成时返回一次。过期或撤销后链接立即失效；
    关闭应用的「允许分享对话记录」开关会让该应用所有分享链接失效。
    """

    __tablename__ = "wf_app_conversation_shares"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_wf_app_conversation_share_token"),
        Index("ix_wf_app_conversation_shares_app", "tenant_id", "app_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="租户 ID")
    app_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="应用 ID")
    conversation_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="会话 ID")
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, comment="分享令牌 SHA-256")
    token_prefix: Mapped[str] = mapped_column(
        String(12), nullable=False, default="", server_default="", comment="分享令牌前缀（展示用）"
    )
    created_by: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="创建人（公开分享为 0）"
    )
    revoked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0", comment="是否已撤销"
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="过期时间；为空表示不过期"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<WfAppConversationShare id={self.id} app={self.app_id} "
            f"conversation={self.conversation_id}>"
        )
