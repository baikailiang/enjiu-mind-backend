"""插件市场 ORM 模型。

设计要点：
- 索引 JSON 是插件目录的**正本**（文件），DB 只存安装记录和发布快照；
- 安装记录按租户 + 引擎实例收口，保留来源与版本，便于审计和回滚解释；
- 不开 DDL 外键（沿用项目约定）。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

PLUGIN_STATUS_PENDING = "pending"
PLUGIN_STATUS_INSTALLING = "installing"
PLUGIN_STATUS_ACTIVE = "active"
PLUGIN_STATUS_REMOVING = "removing"
PLUGIN_STATUS_REMOVED = "removed"
PLUGIN_STATUS_FAILED = "failed"
PLUGIN_STATUS_VALUES = (
    PLUGIN_STATUS_PENDING,
    PLUGIN_STATUS_INSTALLING,
    PLUGIN_STATUS_ACTIVE,
    PLUGIN_STATUS_REMOVING,
    PLUGIN_STATUS_REMOVED,
    PLUGIN_STATUS_FAILED,
)

PLUGIN_SCOPE_TENANT = "tenant"
PLUGIN_SCOPE_SHARED = "shared"
PLUGIN_SCOPE_GLOBAL = "global"


class PluginInstallation(Base):
    __tablename__ = "plugin_installations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="发起安装的租户"
    )
    engine_instance_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="绑定的任务引擎实例；空=全局任务引擎"
    )
    engine_base_url: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="引擎地址快照，用于审计"
    )
    plugin_name: Mapped[str] = mapped_column(String(214), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="install", comment="install | uninstall"
    )
    source_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="npm", comment="npm | git"
    )
    source_url: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="git 源地址；npm 为空"
    )
    source_commit: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="git 固定 commit；npm 为空"
    )
    source_ref: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="安装源描述：包名版本或 git URL#commit"
    )
    install_scope: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PLUGIN_SCOPE_TENANT,
        comment="tenant | shared | global",
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PLUGIN_STATUS_PENDING, index=True
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    engine_job_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    rollback_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    requested_by: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    approved_by: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<PluginInstallation id={self.id} tenant={self.tenant_id} "
            f"name={self.plugin_name!r} status={self.status}>"
        )


class PluginCatalogSnapshot(Base):
    __tablename__ = "plugin_catalog_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bundle_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default="", comment="制品包/索引发布批次"
    )
    index_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    payload: Mapped[str] = mapped_column(
        Text, nullable=False, comment="当时的索引 JSON，用于解释历史安装"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
