"""RAG 会话与消息 ORM 模型。

会话是个人数据：读取与写入都必须同时校验 tenant_id + owner_id。
消息只追加；assistant 消息在流式开始时先建行，结束后原地更新状态与内容。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

MESSAGE_ROLE_USER = "user"
MESSAGE_ROLE_ASSISTANT = "assistant"

MESSAGE_STATUS_STREAMING = "streaming"
MESSAGE_STATUS_COMPLETED = "completed"
MESSAGE_STATUS_EMPTY = "empty"
MESSAGE_STATUS_FAILED = "failed"
MESSAGE_STATUS_STOPPED = "stopped"


class RagConversation(Base):
    __tablename__ = "rag_conversations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "owner_id",
            "client_conversation_id",
            name="uq_rag_conversation_client",
        ),
        Index(
            "ix_rag_conversations_owner_time",
            "tenant_id",
            "owner_id",
            "is_deleted",
            "last_message_at",
        ),
        Index("ix_rag_conversations_kb", "kb_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所有者（用户 id）")
    client_conversation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="前端生成的首条消息幂等键"
    )
    title: Mapped[str] = mapped_column(
        String(100), nullable=False, default="", comment="会话标题；首条问题自动生成，可重命名"
    )
    kb_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="固定检索范围；空表示全部知识库"
    )
    kb_name_snapshot: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="知识库名称快照，库删除后仍可显示"
    )
    doc_ids_json: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="固定文档范围（task_id JSON 数组），空表示不限"
    )
    agent_session_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="agent-engine 会话 id；首轮创建后回写"
    )
    agent_engine_instance_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment="该会话所在租户引擎实例 id；空表示全局实例",
    )
    turn_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="用户提问轮数"
    )
    last_message_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="最后一条消息时间，用于会话排序"
    )
    is_deleted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="是否已删除"
    )
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="删除时间")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )


class RagMessage(Base):
    __tablename__ = "rag_messages"
    __table_args__ = (
        UniqueConstraint(
            "conversation_id", "client_message_id", name="uq_rag_message_client"
        ),
        UniqueConstraint("conversation_id", "reply_to_id", name="uq_rag_message_reply"),
        Index("ix_rag_messages_conversation_id", "conversation_id", "id"),
        Index("ix_rag_messages_conversation_status", "conversation_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    conversation_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属会话")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户（冗余隔离）")
    role: Mapped[str] = mapped_column(String(16), nullable=False, comment="user / assistant")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="问题或回答正文")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="streaming/completed/empty/failed/stopped"
    )
    sources_json: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="assistant 引用源快照（JSON 数组）"
    )
    cited_indices_json: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="回答实际引用的角标序号（JSON 数组）"
    )
    client_message_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="用户消息幂等键"
    )
    reply_to_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="assistant 对应的 user 消息 id"
    )
    retrieval_query: Mapped[Optional[str]] = mapped_column(
        String(2000), nullable=True, comment="实际用于检索的问题（可能经过多轮改写）"
    )
    rewrite_status: Mapped[Optional[str]] = mapped_column(
        String(16), nullable=True, comment="skipped/success/failed"
    )
    model_name: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="作答模型快照"
    )
    prompt_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, comment="输入 token")
    completion_tokens: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="输出 token"
    )
    elapsed_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, comment="本轮耗时")
    finish_reason: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, comment="模型结束原因"
    )
    error_message: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="失败原因（面向用户）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    # 由服务层显式维护：流式状态对账依赖它；不挂 onupdate，
    # 避免数据库时区（SQLite UTC / MySQL 本地）覆盖应用时间导致误判陈旧流
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="更新时间"
    )
