"""浏览器扩展/分享采集记录：网页、选中文字、图片、链接。

采集只负责留下来源与幂等键；内容本身仍走 KnowledgeImportTask 的导入管线。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

CAPTURE_TYPE_PAGE = "page"
CAPTURE_TYPE_SELECTION = "selection"
CAPTURE_TYPE_IMAGE = "image"
CAPTURE_TYPE_LINK = "link"

CAPTURE_STATUS_QUEUED = "queued"
CAPTURE_STATUS_DUPLICATE = "duplicate"
CAPTURE_STATUS_FAILED = "failed"

CAPTURE_VISIBILITY_PRIVATE = "private"
CAPTURE_VISIBILITY_KB = "kb"


class KbCapture(Base):
    """一次用户主动保存（扩展/分享）的记录。"""

    __tablename__ = "kb_captures"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "client_capture_id", name="uq_capture_user_client_id"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    task_id: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, index=True
    )
    client_capture_id: Mapped[str] = mapped_column(String(64), nullable=False)
    capture_type: Mapped[str] = mapped_column(String(16), nullable=False)
    source_url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    canonical_url: Mapped[Optional[str]] = mapped_column(
        String(2048), nullable=True
    )
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    author: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    published_at: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CAPTURE_STATUS_QUEUED, index=True
    )
    error_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )


class UserCaptureSettings(Base):
    """用户的默认保存目标；换浏览器也生效。"""

    __tablename__ = "user_capture_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, nullable=False, unique=True, index=True
    )
    tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    default_kb_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    default_folder_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    default_visibility: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CAPTURE_VISIBILITY_PRIVATE
    )
    #: 用户级记忆隐私开关；任一关闭后，运行策略与个人设置取最严。
    memory_recall_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    memory_capture_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
