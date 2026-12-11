"""学校自建只读连接器（独立功能切片）。

与连接器市场（connector_market）无关：这是本校登记的外部只读接口，
带地址与凭据，可由学校管理员发起真实接入测试，并按角色开放。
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

CONNECTOR_TYPE_READONLY = "readonly"


class SchoolConnector(Base):
    """一条本校只读连接器配置。"""

    __tablename__ = "school_connectors"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_school_connector_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 当前只有只读接口一种
    connector_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default=CONNECTOR_TYPE_READONLY,
        server_default=CONNECTOR_TYPE_READONLY,
    )
    url: Mapped[str] = mapped_column(String(1024), nullable=False)
    #: 接入凭据；只进不出，列表/详情只暴露 has_credential
    credential: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    #: 学校启停
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    #: 最近一次真实测试结果；NULL = 未测试
    last_test_success: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_test_message: Mapped[str] = mapped_column(
        String(500), nullable=False, default="", server_default=""
    )
    last_tested_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SchoolConnectorRoleGrant(Base):
    """连接器 × 角色 的开放记录；granted=False 表示已撤回但保留记录。"""

    __tablename__ = "school_connector_role_grants"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "connector_id", "role_ref", name="uq_connector_role_grant"
        ),
        Index("ix_connector_role_grants_tenant", "tenant_id"),
        Index("ix_connector_role_grants_connector", "connector_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    connector_id: Mapped[int] = mapped_column(Integer, nullable=False)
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
