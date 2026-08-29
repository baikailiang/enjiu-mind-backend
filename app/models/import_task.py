"""
知识文档导入任务 ORM 模型。
"""
import json
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# 导入任务状态
IMPORT_STATUS_PENDING = "pending"
IMPORT_STATUS_PROCESSING = "processing"
IMPORT_STATUS_SUCCESS = "success"
IMPORT_STATUS_FAILED = "failed"

# 未结束的状态，前端统一展示为「导入中」
IMPORT_STATUS_UNFINISHED = (IMPORT_STATUS_PENDING, IMPORT_STATUS_PROCESSING)


class KnowledgeImportTask(Base):
    """一次文档导入对应一条任务记录，异步解析完成后回写状态。"""

    __tablename__ = "knowledge_import_tasks"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, comment="主键"
    )
    task_id: Mapped[str] = mapped_column(
        String(32), nullable=False, unique=True, index=True, comment="任务标识"
    )
    batch_id: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True, comment="批次标识（同一次提交共用）"
    )
    kb_id: Mapped[int] = mapped_column(
        Integer, nullable=False, index=True, comment="所属知识库 ID"
    )
    filename: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="原始文件名"
    )
    file_size: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="文件大小（字节）"
    )
    source_path: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="上传文件落盘路径"
    )
    output_dir: Mapped[str] = mapped_column(
        String(512), nullable=False, default="", comment="解析输出目录"
    )
    config: Mapped[str] = mapped_column(
        Text, nullable=False, comment="解析与索引配置（JSON 字符串）"
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=IMPORT_STATUS_PENDING,
        index=True,
        comment="任务状态：pending/processing/success/failed",
    )
    error_message: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="失败原因"
    )
    worker_id: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, comment="最近一次领取任务的 worker 标识"
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="被投递执行的次数"
    )
    markdown_path: Mapped[Optional[str]] = mapped_column(
        String(512), nullable=True, comment="解析产出的 Markdown 路径"
    )
    image_paths_json: Mapped[str] = mapped_column(
        "image_paths", Text, nullable=False, comment="解析产出的图片路径列表（JSON 数组）"
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="开始处理时间"
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="结束时间（成功或失败）"
    )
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

    @property
    def image_paths(self) -> list[str]:
        """把 JSON 字符串列反序列化成路径列表，供响应模型直接读取。"""
        try:
            data = json.loads(self.image_paths_json or "[]")
        except (TypeError, ValueError):
            return []
        return [str(p) for p in data] if isinstance(data, list) else []

    def __repr__(self) -> str:
        return (
            f"<KnowledgeImportTask task_id={self.task_id!r} "
            f"filename={self.filename!r} status={self.status!r}>"
        )
