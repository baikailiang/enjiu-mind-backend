"""学校管理端组织资料库。

一份资料归属一个组织（`org_units.id`），同一组织下同名资料唯一；
同名再次上传时递增版本并替换物理文件。组织删除为软删除归档，
资料保留在原组织库中，可由管理员迁移到其他有效组织。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class SchoolLibraryMaterial(Base):
    __tablename__ = "school_library_materials"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "org_unit_id", "name", name="uq_school_library_material_name"
        ),
        Index("ix_school_library_materials_org", "tenant_id", "org_unit_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True, comment="所属租户")
    org_unit_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("org_units.id"), nullable=False, comment="所属组织"
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="资料名称")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, comment="资料版本")
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, comment="存储对象 key")
    checksum: Mapped[str] = mapped_column(String(64), nullable=False, default="", comment="SHA-256")
    size_bytes: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="文件大小（字节）"
    )
    content_type: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", comment="上传内容类型"
    )
    uploaded_by: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="上传人用户 id"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )
