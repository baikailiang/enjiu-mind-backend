"""模型 × 角色 的使用授权记录（学校管理端独立功能）。

本表只回答「本校把这个模型开放给了哪些角色」，不参与任何运行时判定：
角色由外部学校系统提供，`role_ref` 是那边的稳定标识，`role_name` 只是
授权时的名称快照（目录改名/离线时仍能展示）。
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


class ModelRoleGrant(Base):
    """一条「模型 → 角色」授权记录。

    `granted=False` 表示已撤回：保留记录是为了在角色目录尚未提供该角色时，
    界面仍能显示“未授权”，而不是整行消失。
    """

    __tablename__ = "model_role_grants"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "model_id", "role_ref", name="uq_model_role_grant"
        ),
        Index("ix_model_role_grants_tenant", "tenant_id"),
        Index("ix_model_role_grants_model", "model_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 学校（tenants.id）
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 模型（ai_models.id）
    model_id: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 外部系统的角色标识；本功能不解释其含义
    role_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 授权时的角色名快照；目录不可用时兜底展示
    role_name: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", server_default=""
    )
    #: 操作人（users.id）；用户删除后保留原值，不做级联
    #: 当前是否处于授权状态；撤回只是置 False，不删行
    granted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    granted_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
