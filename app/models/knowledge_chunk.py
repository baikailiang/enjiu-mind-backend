"""知识分块的 ORM 模型。

Milvus 只存“当前可检索”的向量；分块正文、启停状态和自动/自定义来源以 MySQL
为准，供解析结果页做分块管理。删除/禁用分块时同步删除对应 Milvus 向量。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

CHUNK_SOURCE_AUTO = "auto"
CHUNK_SOURCE_MANUAL = "manual"


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；空表示默认租户"
    )
    kb_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True, comment="知识库 ID")
    task_id: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True, comment="所属导入任务"
    )
    chunk_index: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="在原文档中的顺序"
    )
    media_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default="document", comment="document/image/audio/video"
    )
    content_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="text", comment="text/ocr/transcript/visual"
    )
    section: Mapped[Optional[str]] = mapped_column(
        String(512), nullable=True, comment="标题路径"
    )
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="分块正文")
    parent_content: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="父块正文：表格整表或所在小节，命中子块后展开"
    )
    start_ms: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="音视频起始毫秒；文档为 0"
    )
    end_ms: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, comment="音视频结束毫秒；文档为 0"
    )
    speakers: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", comment="音视频说话人，逗号分隔"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, comment="是否参与检索"
    )
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, default=CHUNK_SOURCE_AUTO, comment="auto/manual"
    )
    milvus_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True, index=True, comment="Milvus 主键；禁用/未向量化为空"
    )
    milvus_collection: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="所在 Milvus 集合"
    )
    embedding_model_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="生成该向量的模型记录 ID"
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, comment="乐观锁版本"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False,
        comment="更新时间",
    )

    def __repr__(self) -> str:
        return (
            f"<KnowledgeChunk id={self.id} task_id={self.task_id!r} "
            f"index={self.chunk_index} enabled={self.enabled}>"
        )
