"""云端协作项目。每条共享消息对应一个现有的 AgentTask 执行记录。"""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class CollabProject(Base):
    __tablename__ = "collab_projects"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    owner_id: Mapped[int] = mapped_column(Integer, nullable=False)
    repository: Mapped[str | None] = mapped_column(String(180), nullable=True)
    repository_branch: Mapped[str | None] = mapped_column(String(150), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CollabMember(Base):
    __tablename__ = "collab_project_members"
    __table_args__ = (Index("ix_collab_member_user", "user_id", "project_id"),)

    project_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("collab_projects.id"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)


class CollabThread(Base):
    __tablename__ = "collab_threads"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("collab_projects.id"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    created_by: Mapped[int] = mapped_column(Integer, nullable=False)
    next_turn: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    board_status: Mapped[str] = mapped_column(String(16), nullable=False, default="todo", server_default="todo")
    assignee_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    due_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    card_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CollabHandoff(Base):
    __tablename__ = "collab_handoffs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("collab_threads.id"), nullable=False, index=True
    )
    actor_id: Mapped[int] = mapped_column(Integer, nullable=False)
    from_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    to_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_completed_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CollabProjectFile(Base):
    """Immutable contents of an uploaded or archived project file."""

    __tablename__ = "collab_project_files"
    __table_args__ = (
        UniqueConstraint("project_id", "uploader_id", "request_id", name="uq_collab_file_request"),
        UniqueConstraint("project_id", "source_artifact_id", name="uq_collab_file_artifact"),
        Index("ix_collab_files_project_visible", "project_id", "removed_at", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(32), ForeignKey("collab_projects.id"), nullable=False)
    uploader_id: Mapped[int] = mapped_column(Integer, nullable=False)
    request_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    name: Mapped[str] = mapped_column(String(180), nullable=False)
    mime: Mapped[str] = mapped_column(String(128), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    source_thread_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_artifact_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CollabRepoJob(Base):
    __tablename__ = "collab_repo_jobs"
    __table_args__ = (
        UniqueConstraint("thread_id", "user_id", "request_id", name="uq_collab_repo_request"),
        Index("ix_collab_repo_dispatch", "status", "lease_until"),
        Index("ix_collab_repo_thread", "thread_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    thread_id: Mapped[str] = mapped_column(String(32), ForeignKey("collab_threads.id"), nullable=False)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    request_id: Mapped[str] = mapped_column(String(32), nullable=False)
    repository: Mapped[str] = mapped_column(String(180), nullable=False)
    branch: Mapped[str] = mapped_column(String(150), nullable=False)
    base_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    spec_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    lease_until: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_token: Mapped[str | None] = mapped_column(String(32), nullable=True)
    patch: Mapped[str | None] = mapped_column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True)
    changes_json: Mapped[str | None] = mapped_column(Text().with_variant(MEDIUMTEXT(), "mysql"), nullable=True)
    patch_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    test_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    test_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    approved_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pr_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
