"""知识库目录：文件夹层级。

导入任务仍是一份文档；`folder_id` 决定它挂在目录树的哪个位置。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class KnowledgeFolder(Base):
    __tablename__ = "knowledge_folders"
    __table_args__ = (
        UniqueConstraint("kb_id", "parent_id", "name", name="uq_kb_folder_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；空表示默认租户"
    )
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True, comment="知识库 ID")
    parent_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="父文件夹；空表示根目录"
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="文件夹名称")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="排序")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False,
        comment="更新时间",
    )
