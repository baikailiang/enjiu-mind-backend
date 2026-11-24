"""智能专题：按文档内容自动归纳的分组。

专题与手动目录正交：目录仍由用户维护，专题由后台根据文档画像聚类生成，
支持人工改名/移动/合并，重建时保留人工调整。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

TOPIC_SOURCE_AUTO = "auto"
TOPIC_SOURCE_MANUAL = "manual"

TOPIC_STATUS_ACTIVE = "active"
TOPIC_STATUS_HIDDEN = "hidden"

TOPIC_JOB_STATUS_QUEUED = "queued"
TOPIC_JOB_STATUS_RUNNING = "running"
TOPIC_JOB_STATUS_SUCCESS = "success"
TOPIC_JOB_STATUS_FAILED = "failed"

TOPIC_JOB_MODE_INCREMENTAL = "incremental"
TOPIC_JOB_MODE_REBUILD = "rebuild"


class KnowledgeTopic(Base):
    """一个自动/手工专题。"""

    __tablename__ = "knowledge_topics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    keywords_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOPIC_SOURCE_AUTO
    )
    #: 用户改过名后不再被自动命名覆盖
    name_locked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    #: 专题向量中心（JSON float 数组）；用于增量归属与重建
    centroid_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    doc_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cover_task_id: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOPIC_STATUS_ACTIVE, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class KnowledgeTopicDocument(Base):
    """文档 -> 专题归属；一份文档只保留一个主专题。"""

    __tablename__ = "knowledge_topic_documents"
    __table_args__ = (
        UniqueConstraint("task_id", name="uq_topic_document_task"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    topic_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOPIC_SOURCE_AUTO
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class KnowledgeTopicJob(Base):
    """一次专题整理任务，供前端轮询进度。"""

    __tablename__ = "knowledge_topic_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    batch_id: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True
    )
    mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOPIC_JOB_MODE_INCREMENTAL
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOPIC_JOB_STATUS_QUEUED, index=True
    )
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
