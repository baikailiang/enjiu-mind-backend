"""AI 安全策略：租户/智能体覆盖与策略变更审计。"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

SECURITY_SCOPE_TENANT = "tenant"
SECURITY_SCOPE_AGENT = "agent"
SECURITY_SCOPE_ENGINE_AGENT = "engine_agent"
SECURITY_SCOPE_VALUES = (
    SECURITY_SCOPE_TENANT,
    SECURITY_SCOPE_AGENT,
    SECURITY_SCOPE_ENGINE_AGENT,
)


class SecurityPolicy(Base):
    __tablename__ = "security_policies"
    __table_args__ = (
        UniqueConstraint("tenant_id", "scope", "target_id",
                         name="uq_security_policy_tenant_scope_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    settings_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SecurityPolicyAudit(Base):
    __tablename__ = "security_policy_audits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    actor_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    before_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    after_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    diff_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )