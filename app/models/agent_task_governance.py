"""通用任务治理：租户/用户配额、每日用量与操作审计。"""
from datetime import date, datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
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

#: user_id = 0 表示“租户默认策略”；用 0 而不是 NULL，确保唯一键在 MySQL 上生效
TENANT_DEFAULT_USER_ID = 0


class AgentTaskQuotaPolicy(Base):
    """任务配额策略：用户级覆盖 > 租户默认 > 环境变量默认。"""

    __tablename__ = "agent_task_quota_policies"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "user_id", name="uq_agent_task_quota_tenant_user"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=TENANT_DEFAULT_USER_ID,
        comment="0=租户默认策略；>0=用户覆盖",
    )
    max_concurrent_runs: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="同时在跑任务上限；0=不限"
    )
    runs_per_day: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="每日启动运行上限；0=不限"
    )
    tokens_per_day: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="每日 token 上限；0=不限"
    )
    max_creates_per_minute: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="每分钟创建任务上限；0=不限"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, comment="策略是否启用"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AgentTaskUsageDaily(Base):
    """按“租户 + 用户 + 日期”累计的运行次数、token 与分钟级创建计数。"""

    __tablename__ = "agent_task_usage_daily"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "user_id",
            "usage_date",
            name="uq_agent_task_usage_tenant_user_date",
        ),
        Index(
            "ix_agent_task_usage_tenant_date", "tenant_id", "usage_date"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    usage_date: Mapped[date] = mapped_column(Date, nullable=False)
    runs_started: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    tokens_used: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    minute_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="最近一次创建所在的 Unix 分钟"
    )
    minute_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="该分钟内的创建次数"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AgentTaskAuditLog(Base):
    """任务操作审计：任务动作、工具调用、审批和产物下载。"""

    __tablename__ = "agent_task_audit_logs"
    __table_args__ = (
        Index(
            "ix_agent_task_audit_tenant_created", "tenant_id", "created_at"
        ),
        Index("ix_agent_task_audit_task_created", "task_id", "created_at"),
        Index("ix_agent_task_audit_user_created", "user_id", "created_at"),
        UniqueConstraint("dedupe_key", name="uq_agent_task_audit_dedupe"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, index=True
    )
    task_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True
    )
    run_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, index=True
    )
    event_type: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True
    )
    tool_name: Mapped[str] = mapped_column(
        String(128), nullable=False, default=""
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    args_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    result_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=""
    )
    detail_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    client_ip: Mapped[str] = mapped_column(
        String(64), nullable=False, default=""
    )
    dedupe_key: Mapped[Optional[str]] = mapped_column(
        String(191), nullable=True, comment="引擎事件去重键；空值不参与唯一约束"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, index=True
    )
