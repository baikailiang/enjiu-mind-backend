"""工作流发布应用（Workflow App）。

发布应用 = 固定某个已发布版本 + 对外使用入口。应用与编辑器分离：
使用者只看开始节点输入和最终结果，不接触草稿、节点配置和运行日志。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

#: 访问模式。第一版只开放 tenant；为后续分享/API Key 预留。
APP_ACCESS_TENANT = "tenant"


class WfWorkflowApp(Base):
    __tablename__ = "wf_workflow_apps"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_wf_workflow_app_slug"),
        Index("ix_wf_workflow_apps_tenant", "tenant_id", "is_enabled", "created_at"),
        Index("ix_wf_workflow_apps_workflow", "workflow_id", "is_enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    workflow_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="来源工作流")
    #: 固定使用的发布版本；发布新版本不会自动改变应用行为。
    version_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="固定发布版本行 ID")
    version: Mapped[int] = mapped_column(Integer, nullable=False, comment="固定发布版本号")
    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="应用名称")
    slug: Mapped[str] = mapped_column(String(64), nullable=False, comment="访问路径标识")
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="应用说明"
    )
    icon: Mapped[str] = mapped_column(
        String(32), nullable=False, default="🧩", server_default="🧩", comment="应用图标"
    )
    access_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=APP_ACCESS_TENANT,
        server_default=APP_ACCESS_TENANT,
        comment="访问方式：tenant / token",
    )
    #: 公开分享/API 使用的访问令牌只保存 hash；明文只在生成时返回一次。
    access_token_hash: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="访问令牌 SHA-256"
    )
    access_token_prefix: Mapped[Optional[str]] = mapped_column(
        String(16), nullable=True, comment="访问令牌前缀，仅用于展示"
    )
    #: 令牌明文：按需求允许管理员在「分享与接入」里再次查看上次生成的内容。
    #: 校验仍走 hash；这个字段只在管理员接口里返回（列表 / 详情）。
    access_token_plain: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="访问令牌明文（仅管理员可见）"
    )
    #: 公开运行时使用的执行身份；知识库/文件权限按这个用户判断。
    run_as_user_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="应用执行身份用户 ID"
    )
    #: 每日运行上限（按应用运行记录统计）；0 表示不限制。
    daily_run_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="每日运行上限，0=不限制"
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1", comment="是否启用"
    )
    created_by: Mapped[int] = mapped_column(Integer, nullable=False, comment="创建人")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
        comment="更新时间",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfWorkflowApp id={self.id} slug={self.slug!r} wf={self.workflow_id}>"
