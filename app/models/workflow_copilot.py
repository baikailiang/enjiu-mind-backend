"""工作流 AI 编排会话。

一次自然语言生成 = 一条会话 + 一个新建草稿工作流。会话记录提示词、生成状态、
所用模型与 token，便于审计和问题复现；生成结果最终写回 wf_workflows.graph_dsl。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

COPILOT_STATUS_PENDING = "pending"
COPILOT_STATUS_RUNNING = "running"
#: P1 编辑已有工作流：图已生成、等待用户「应用/放弃」
COPILOT_STATUS_PREVIEW = "preview"
#: P2 多轮会话：上一轮已应用，等待用户继续输入
COPILOT_STATUS_ACTIVE = "active"
COPILOT_STATUS_COMMITTED = "committed"
COPILOT_STATUS_FAILED = "failed"
COPILOT_STATUS_CANCELLED = "cancelled"
COPILOT_TERMINAL_STATUSES = {
    COPILOT_STATUS_COMMITTED,
    COPILOT_STATUS_FAILED,
    COPILOT_STATUS_CANCELLED,
}


class WfCopilotSession(Base):
    __tablename__ = "wf_copilot_sessions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "client_session_id",
            name="uq_wf_copilot_session_client",
        ),
        Index("ix_wf_copilot_sessions_user_time", "tenant_id", "user_id", "created_at"),
        Index("ix_wf_copilot_sessions_workflow", "workflow_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    workflow_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="目标工作流")
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="发起人")
    client_session_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="前端幂等键，防双击创建两份草稿"
    )
    mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="create", server_default="create", comment="create/edit"
    )
    #: P2 节点级修改：只允许模型修改这个节点及其必要连线
    scope_node_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="节点级修改的 scope"
    )
    prompt: Mapped[str] = mapped_column(Text, nullable=False, comment="用户自然语言需求")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=COPILOT_STATUS_PENDING,
        server_default=COPILOT_STATUS_PENDING, comment="pending/running/preview/active/committed/failed/cancelled",
    )
    base_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="生成基于的工作流 revision"
    )
    #: 正在预览、尚未提交的完整图（JSON DSL）。Apply 时以它为准。
    working_graph_json: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="预览中的完整图 DSL"
    )
    #: 已写入 wf_copilot_events 的最大 seq，用于断线重连
    last_seq: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="事件序号游标"
    )
    #: 多 worker 下防止同一会话被两个 worker 同时生成
    lease_owner: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, comment="生成租约持有者")
    lease_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="生成租约到期")
    #: P2 轮次；每轮应用后 +1
    turn_no: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="已应用轮次"
    )
    model_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True, comment="生成模型")
    plan_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="最终结构化计划/DSL")
    node_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="生成节点数"
    )
    edge_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="生成连线数"
    )
    prompt_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="输入 token"
    )
    completion_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="输出 token"
    )
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, comment="失败分类码")
    error_message: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True, comment="失败原因")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, comment="结束时间")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfCopilotSession id={self.id} wf={self.workflow_id} status={self.status!r}>"


class WfCopilotEvent(Base):
    """会话事件（断线重连 / 多 worker 广播的事实来源）。"""

    __tablename__ = "wf_copilot_events"
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="uq_wf_copilot_event_seq"),
        Index("ix_wf_copilot_events_session", "session_id", "seq"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    session_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属会话")
    seq: Mapped[int] = mapped_column(Integer, nullable=False, comment="会话内递增序号")
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="SSE 事件名")
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, comment="事件 data JSON")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )


class WfCopilotMessage(Base):
    """P2 多轮对话消息。"""

    __tablename__ = "wf_copilot_messages"
    __table_args__ = (Index("ix_wf_copilot_messages_session", "session_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    session_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属会话")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户（冗余隔离）")
    role: Mapped[str] = mapped_column(String(16), nullable=False, comment="user / assistant")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="消息正文")
    turn_no: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0", comment="轮次")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )


class WfCopilotTurn(Base):
    """P2 每轮修改快照，用于分轮撤销。"""

    __tablename__ = "wf_copilot_turns"
    __table_args__ = (
        UniqueConstraint("session_id", "turn_no", name="uq_wf_copilot_turn_no"),
        Index("ix_wf_copilot_turns_session", "session_id", "turn_no"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    session_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属会话")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    turn_no: Mapped[int] = mapped_column(Integer, nullable=False, comment="轮次号")
    prompt: Mapped[str] = mapped_column(Text, nullable=False, comment="本轮用户需求")
    ops_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="本轮应用的图操作")
    before_graph_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="本轮前完整图")
    after_revision: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, comment="本轮提交后的 revision")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="applied", server_default="applied",
        comment="applied/rejected/failed",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
