"""学校自建 / 预置专家（独立功能切片）。

专家由名称、说明、指令与「一个技能 + 一个知识库」引用组成；
启停与角色开放独立于引用资源自身状态。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

EXPERT_SOURCE_LOCAL = "local"
EXPERT_SOURCE_PRESET = "preset"


class SchoolExpert(Base):
    __tablename__ = "school_experts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_school_expert_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    #: local=本校自建；preset=企业预置
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default=EXPERT_SOURCE_LOCAL,
        server_default=EXPERT_SOURCE_LOCAL,
    )
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    #: 引用资源（可空）：最多一个技能 + 一个知识库
    skill_pack_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    knowledge_base_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SchoolExpertRoleGrant(Base):
    """专家 × 角色的开放记录；granted=False 表示已撤回但保留。"""

    __tablename__ = "school_expert_role_grants"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "expert_id", "role_ref", name="uq_expert_role_grant"
        ),
        Index("ix_expert_role_grants_tenant", "tenant_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    expert_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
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
