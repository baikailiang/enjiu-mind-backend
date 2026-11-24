"""文档知识地图。

每份导入任务（task_id）一份地图：目录、章节摘要、表格目录、文档简报。
智能体通过工具读取它来做全局判断，不把整篇文档塞进 prompt。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

MAP_STATUS_BUILDING = "building"
MAP_STATUS_READY = "ready"
MAP_STATUS_FAILED = "failed"


class KnowledgeDocumentMap(Base):
    __tablename__ = "knowledge_document_maps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    task_id: Mapped[str] = mapped_column(
        String(32), nullable=False, unique=True, index=True
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=MAP_STATUS_BUILDING
    )
    version: Mapped[str] = mapped_column(String(64), nullable=False, default="1")
    brief: Mapped[str] = mapped_column(Text, nullable=False, default="")
    outline_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    sections_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    tables_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    model_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"<KnowledgeDocumentMap task_id={self.task_id!r} "
            f"status={self.status} version={self.version}>"
        )
