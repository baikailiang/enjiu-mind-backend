"""
模型模块的授权、校内角色授权与接入测试记录。

三张表围绕同一个目标：把「平台模型」从“默认人人可用”改成“平台授了才可用”，
并让学校维度能回答三个问题：

- `model_tenant_access`：这条平台模型授给了哪些学校、是否仍在有效期内；
- `model_test_results`：这条模型最近测过没有、结果如何（错误已脱敏）。

与 `ai_models` 的关系都是 `model_id` 逻辑外键：模型删除时由服务层一并清理，
不在数据库层做级联 —— 与项目里其他关联表（grants / kb_members）保持一致。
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

# 平台模型对学校的授权状态
ACCESS_STATUS_AUTHORIZED = "authorized"
ACCESS_STATUS_REVOKED = "revoked"
ACCESS_STATUSES = (ACCESS_STATUS_AUTHORIZED, ACCESS_STATUS_REVOKED)


class ModelTenantAccess(Base):
    """平台模型 × 学校 的授权状态。

    `status='authorized'` 且未过期才算可用；`revoked` 保留一行是为了让界面
    能显示“曾经授权、现已撤回”，而不是退回到“从未授权”的空白。
    """

    __tablename__ = "model_tenant_access"
    __table_args__ = (
        UniqueConstraint("tenant_id", "model_id", name="uq_model_tenant_access"),
        Index("ix_model_tenant_access_model", "model_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 被授权的学校（tenants.id）
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    #: 平台模型（ai_models.id，tenant_id=0 的那批）
    model_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    #: 学校侧启用：与平台全局启停、企业授权互相独立；false=本校停用但保留授权
    school_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1",
        comment="学校侧启用；false=本校停用但保留授权",
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=ACCESS_STATUS_AUTHORIZED,
        comment="authorized / revoked",
    )
    #: 到期时间；NULL = 永久有效
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    #: 企业端模型授权同步租约到期时间；NULL = 不启用租约（本地平台模型）
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    remark: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="授权备注"
    )
    #: 谁授的（平台超管用户 id）
    granted_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ModelTestResult(Base):
    """一次接入测试的结果。错误信息在写入前已脱敏、截断。"""

    __tablename__ = "model_test_results"
    __table_args__ = (
        Index("ix_model_test_results_model", "model_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    #: 发起测试时所在的租户（平台模型为超管所在租户）
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    model_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    tested_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 失败原因（已脱敏）；成功时为空串
    error: Mapped[str] = mapped_column(
        String(500), nullable=False, default="", comment="脱敏后的失败原因"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
