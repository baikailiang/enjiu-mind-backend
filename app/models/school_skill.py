"""学校技能管理的附加数据：版本记录 + 角色开放。

技能包本体仍是 `skill_packs`（复用现有导入/解析/存储）；这里只补
「历史版本 + 当前启用版本」与「按角色开放」两件事。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class SchoolSkillVersion(Base):
    __tablename__ = "school_skill_versions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "skill_pack_id", "version", name="uq_skill_version"
        ),
        Index("ix_school_skill_versions_pack", "skill_pack_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    skill_pack_id: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 当前启用版本；同一技能同时最多一条为 True
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )


class SchoolSkillRoleGrant(Base):
    __tablename__ = "school_skill_role_grants"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "skill_pack_id", "role_ref", name="uq_skill_role_grant"
        ),
        Index("ix_skill_role_grants_tenant", "tenant_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    skill_pack_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    role_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    role_name: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default=""
    )
    granted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    granted_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
