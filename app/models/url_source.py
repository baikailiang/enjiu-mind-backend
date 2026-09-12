"""Persisted URL crawl sources and their discovered pages."""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class UrlSource(Base):
    __tablename__ = "knowledge_url_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    root_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    # 与同一次 API 提交的文件任务共用批次，便于 URL-only 提交被前端追踪。
    batch_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    active_batch_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    last_batch_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    sync_status: Mapped[str] = mapped_column(String(16), nullable=False, default="idle")
    last_sync_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    last_sync_pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_sync_imported: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_sync_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    config: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    sync_frequency: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    next_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, index=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


class UrlPage(Base):
    __tablename__ = "knowledge_url_pages"
    __table_args__ = (
        UniqueConstraint("source_id", "canonical_url_hash", name="uq_url_page_source_url"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    canonical_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    canonical_url_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    title: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    etag: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    last_modified: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    task_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    previous_task_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    original_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    last_seen_batch_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
