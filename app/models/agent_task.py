"""通用智能体任务。

与文档问答的 RagConversation 分开：任务不绑定知识库/文档，输入即目标，
执行过程由 agent-engine 的通用任务智能体承担，结果与计划/工具时间线回写本表。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

TASK_STATUS_QUEUED = "queued"
TASK_STATUS_RUNNING = "running"
TASK_STATUS_COMPLETED = "completed"
TASK_STATUS_FAILED = "failed"
TASK_STATUS_STOPPED = "stopped"

TASK_STATUSES = (
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    TASK_STATUS_COMPLETED,
    TASK_STATUS_FAILED,
    TASK_STATUS_STOPPED,
)

PERMISSION_MODE_DEFAULT = "default"


class AgentTask(Base):
    __tablename__ = "agent_tasks"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "client_request_id", name="uq_agent_task_user_client"
        ),
        Index("ix_agent_tasks_tenant_updated", "tenant_id", "updated_at"),
        Index("ix_agent_tasks_user_updated", "user_id", "updated_at"),
        Index("ix_agent_tasks_thread_created", "thread_id", "created_at"),
        UniqueConstraint("collab_thread_id", "turn_index", name="uq_agent_tasks_collab_turn"),
        Index("ix_agent_tasks_collab_queue", "status", "collab_dispatch_after"),
        Index("ix_agent_tasks_collab_stop", "collab_stop_requested", "status", "collab_dispatch_after"),
        UniqueConstraint("collab_retry_of_id", name="uq_agent_tasks_collab_retry"),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键"
    )
    tenant_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="所属租户"
    )
    user_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="发起用户"
    )
    title: Mapped[str] = mapped_column(
        String(200), nullable=False, default="", comment="首次输入生成的展示标题"
    )
    input_text: Mapped[str] = mapped_column(
        Text, nullable=False, comment="用户第一次输入的完整任务目标"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TASK_STATUS_QUEUED, index=True
    )
    permission_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PERMISSION_MODE_DEFAULT
    )
    model_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="模型中心选择的大模型 id"
    )
    model_name: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="创建时的模型名快照"
    )
    engine_instance_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="任务引擎实例 id；空表示全局任务引擎"
    )
    engine_agent_id: Mapped[str] = mapped_column(
        String(128), nullable=False, default="task-agent"
    )
    engine_run_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, unique=True, index=True
    )
    engine_session_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    plan_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="[]", comment="计划步骤快照"
    )
    team_json: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="Team 配置快照（Lead/成员/是否启用）"
    )
    team_state_json: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="Team 成员和共享任务板快照"
    )
    tools_json: Mapped[str] = mapped_column(
        Text().with_variant(MEDIUMTEXT(), "mysql"),
        nullable=False,
        default="[]",
        comment="工具调用时间线快照",
    )
    result_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(String(1000), nullable=True)
    usage_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", comment="token/轮次用量快照"
    )
    pending_input_json: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="等待用户确认/回答的请求快照"
    )
    usage_counted_run_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="已计入每日用量的 run id，防止重复记账"
    )
    client_request_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="前端幂等键"
    )
    thread_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="多轮线程 id；首轮=自身 id"
    )
    parent_task_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="追问的上一轮任务 id"
    )
    turn_index: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="线程内轮次，从 0 开始"
    )
    collab_thread_id: Mapped[Optional[str]] = mapped_column(
        String(32), ForeignKey("collab_threads.id", name="fk_agent_tasks_collab_thread"), nullable=True
    )
    collab_dispatch_after: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    collab_stop_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="0")
    collab_retry_of_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    collab_files_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    watcher_owner: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="持有事件消费租约的进程标识"
    )
    watcher_lease_until: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="事件消费租约到期时间；过期可被其他进程接管"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AgentTaskArtifact(Base):
    """任务产物：引擎工作区文件回传到对象存储后的索引。"""

    __tablename__ = "agent_task_artifacts"
    __table_args__ = (
        UniqueConstraint(
            "task_id", "source_path", name="uq_agent_task_artifact_source"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    mime: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    source_path: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


ATTACHMENT_STATUS_READY = "ready"


class AgentTaskAttachment(Base):
    """用户上传的任务附件；文件本体在对象存储，表里只存元数据。"""

    __tablename__ = "agent_task_attachments"
    __table_args__ = (
        Index(
            "ix_agent_task_attach_tenant_user",
            "tenant_id",
            "user_id",
            "created_at",
        ),
        Index("ix_agent_task_attach_thread", "thread_id", "created_at"),
        Index("ix_agent_task_attach_task", "uploaded_task_id"),
        Index("ix_agent_task_attach_sha", "tenant_id", "sha256"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    thread_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="绑定后的多轮线程 id"
    )
    uploaded_task_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="首次使用该附件的任务 id"
    )
    name: Mapped[str] = mapped_column(String(512), nullable=False, comment="原始文件名")
    mime: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ATTACHMENT_STATUS_READY
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AgentTaskAttachmentLink(Base):
    """某一轮任务实际使用了哪些附件。"""

    __tablename__ = "agent_task_attachment_links"
    __table_args__ = (
        UniqueConstraint(
            "task_id", "attachment_id", name="uq_agent_task_attachment_link"
        ),
        Index("ix_agent_task_attachment_link_task", "task_id"),
        Index("ix_agent_task_attachment_link_attachment", "attachment_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False)
    attachment_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class AgentTaskEvent(Base):
    """归一化任务事件；SSE 回放与断线续传的事实来源。

    engine_seq 用于消费 watcher 重启时的去重，避免同一引擎事件重复落库。
    """

    __tablename__ = "agent_task_events"
    __table_args__ = (
        UniqueConstraint(
            "task_id",
            "run_id",
            "engine_seq",
            "type",
            name="uq_agent_task_event_engine",
        ),
        Index("ix_agent_task_events_task_id_id", "task_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    engine_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
