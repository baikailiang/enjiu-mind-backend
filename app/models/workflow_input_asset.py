"""
工作流运行输入的用户上传资产（文档 / 图片）。

资产是**短期**对象：上传时校验并（图片）重新编码，运行输入里只引用 `asset://id`。
执行器按 tenant_id + workflow_id 再校验一次，避免把 A 工作流的资产喂给 B。
过期清理由 Celery 定时任务与上传时的机会式清理共同完成（见 app/tasks/workflow_input_tasks.py）。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base


class WfInputAsset(Base):
    __tablename__ = "wf_input_assets"
    __table_args__ = (
        Index("ix_wf_input_assets_tenant_workflow", "tenant_id", "workflow_id", "created_at"),
        Index("ix_wf_input_assets_expires", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属租户")
    workflow_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="所属工作流")
    uploader_id: Mapped[int] = mapped_column(Integer, nullable=False, comment="上传人用户ID")
    kind: Mapped[str] = mapped_column(String(16), nullable=False, comment="document / image")
    original_name: Mapped[str] = mapped_column(String(255), nullable=False, comment="原始文件名")
    content_type: Mapped[str] = mapped_column(String(128), nullable=False, comment="实际内容类型")
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, comment="存储后的字节数")
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, comment="内容指纹")
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False, unique=True, comment="对象存储 key")
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="过期时间")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<WfInputAsset id={self.id} tenant={self.tenant_id} wf={self.workflow_id} kind={self.kind!r}>"
