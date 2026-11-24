"""
KnowledgeBase ORM 模型。
"""
from datetime import datetime

from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class KnowledgeBase(Base):
    __tablename__ = "knowledge_bases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True, comment="知识库名称")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", comment="描述")
    category: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True, comment="知识库分类名称（展示冗余）"
    )
    category_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属分类目录节点"
    )
    scene: Mapped[str] = mapped_column(
        String(32), nullable=False, default="general", comment="场景标签"
    )
    icon: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="图标标识"
    )
    embedding_model_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
        comment="本库使用的向量模型（ai_models.id）；空表示跟随模型中心的默认向量模型",
    )
    doc_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, comment="文档数量")
    is_deleted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="是否已删除"
    )
    deleted_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="删除时间"
    )
    # ── 多租户与组织权限三维元数据（防盗标签）。全部可空：存量库由回填脚本
    # 补默认租户 + 全校公开；读取侧对 NULL 有兜底（见 permission_service）
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；空表示默认租户"
    )
    scope_type: Mapped[Optional[str]] = mapped_column(
        String(32), nullable=True, comment="范围类型：tenant/college/department/class/team"
    )
    scope_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="范围组织 ID（scope_type=tenant 时空）"
    )
    owner_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所有者（创建人）"
    )
    visibility: Mapped[Optional[str]] = mapped_column(
        String(16),
        nullable=True,
        comment="可见性：PUBLIC_TENANT/SCOPE/PRIVATE；空按 PUBLIC_TENANT 处理",
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )

    def __repr__(self) -> str:
        return f"<KnowledgeBase id={self.id} name={self.name!r}>"
