"""租户级 agent-engine 实例映射。

同一租户可以绑定多个用途的引擎实例（绑定键是 tenant_id + purpose）：
- document：文档智能体（只读、shell 关闭）；
- task：通用任务智能体（shell/文件工具开启）。

未绑定租户仍回落到对应的全局 AGENT_ENGINE_* / AGENT_TASK_* 配置。
引擎令牌只存 Fernet 密文，接口只返回脱敏值。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

ENGINE_PURPOSE_DOCUMENT = "document"
ENGINE_PURPOSE_TASK = "task"
ENGINE_PURPOSES = (ENGINE_PURPOSE_DOCUMENT, ENGINE_PURPOSE_TASK)


class AgentEngineInstance(Base):
    __tablename__ = "agent_engine_instances"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "purpose", name="uq_agent_engine_instance_tenant_purpose"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="绑定的租户"
    )
    purpose: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ENGINE_PURPOSE_DOCUMENT,
        comment="引擎用途：document | task",
    )
    name: Mapped[str] = mapped_column(
        String(128), nullable=False, default="", comment="实例显示名"
    )
    base_url: Mapped[str] = mapped_column(
        String(512), nullable=False, comment="引擎地址，例如 http://127.0.0.1:9001"
    )
    token_encrypted: Mapped[str] = mapped_column(
        Text, nullable=False, comment="X-Engine-Token 的 Fernet 密文"
    )
    agent_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="该实例使用的智能体 id；空用用途默认"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, comment="是否启用该用途的独立实例"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return (
            f"<AgentEngineInstance tenant_id={self.tenant_id} "
            f"purpose={self.purpose} base_url={self.base_url!r} "
            f"enabled={self.enabled}>"
        )
