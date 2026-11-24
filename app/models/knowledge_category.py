"""知识库分类目录。

分类是租户级的一棵树，知识库通过 `category_id` 挂到某个分类；
分类可以自由新增、重命名、移动，删除前必须为空。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class KnowledgeCategory(Base):
    __tablename__ = "knowledge_categories"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "parent_id", "name", name="uq_tenant_category_name"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="所属租户"
    )
    parent_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="父分类；空表示根分类"
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False, comment="分类名称")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="排序")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False,
        comment="更新时间",
    )
