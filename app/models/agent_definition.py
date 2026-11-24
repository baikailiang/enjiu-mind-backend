"""可执行智能体定义（Team 成员注册表）。

与前端 `/agents` 的展示卡片不同，这里保存真正进入 dsh preset 的定义：
persona、工具白名单、写入范围、输出契约和发布状态。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

AGENT_STATUS_DRAFT = "draft"
AGENT_STATUS_PUBLISHED = "published"
AGENT_STATUS_DISABLED = "disabled"

AGENT_STATUSES = (
    AGENT_STATUS_DRAFT,
    AGENT_STATUS_PUBLISHED,
    AGENT_STATUS_DISABLED,
)


class AgentDefinition(Base):
    __tablename__ = "agent_definitions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "slug", name="uq_agent_definitions_slug"),
    )

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键"
    )
    tenant_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="所属租户"
    )
    slug: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="稳定标识，对应 dsh preset id"
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    role: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")

    model_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="模型中心模型；空=跟随 Team 引擎/任务"
    )
    max_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reasoning_effort: Mapped[str] = mapped_column(String(16), nullable=False, default="")

    tools_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    write_scopes_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    read_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    output_contract_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}"
    )

    team_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=AGENT_STATUS_DRAFT, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    created_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
