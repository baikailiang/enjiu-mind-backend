"""知识分块管理表。

Revision ID: 0055_knowledge_chunks
Revises: 0054_conversation_shares
Create Date: 2026-10-30
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0055_knowledge_chunks"
down_revision: str = "0054_conversation_shares"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "knowledge_chunks" in inspector.get_table_names():
        return
    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户"),
        sa.Column("kb_id", sa.Integer(), nullable=False, comment="知识库 ID"),
        sa.Column("task_id", sa.String(length=32), nullable=False, comment="所属导入任务"),
        sa.Column("chunk_index", sa.Integer(), nullable=False, server_default="0", comment="原文档顺序"),
        sa.Column("media_type", sa.String(length=16), nullable=False, server_default="document", comment="媒体类型"),
        sa.Column("content_kind", sa.String(length=16), nullable=False, server_default="text", comment="内容来源"),
        sa.Column("section", sa.String(length=512), nullable=True, comment="标题路径"),
        sa.Column("content", sa.Text(), nullable=False, comment="分块正文"),
        sa.Column("start_ms", sa.BigInteger(), nullable=False, server_default="0", comment="音视频起始毫秒"),
        sa.Column("end_ms", sa.BigInteger(), nullable=False, server_default="0", comment="音视频结束毫秒"),
        sa.Column("speakers", sa.String(length=255), nullable=False, server_default="", comment="说话人"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1", comment="是否参与检索"),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="auto", comment="auto/manual"),
        sa.Column("milvus_id", sa.BigInteger(), nullable=True, comment="Milvus 主键"),
        sa.Column("milvus_collection", sa.String(length=255), nullable=True, comment="Milvus 集合"),
        sa.Column("embedding_model_id", sa.Integer(), nullable=True, comment="向量模型记录 ID"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1", comment="乐观锁版本"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="更新时间"),
    )
    op.create_index("ix_knowledge_chunks_tenant", "knowledge_chunks", ["tenant_id"])
    op.create_index("ix_knowledge_chunks_kb", "knowledge_chunks", ["kb_id"])
    op.create_index("ix_knowledge_chunks_task", "knowledge_chunks", ["task_id"])
    op.create_index("ix_knowledge_chunks_milvus", "knowledge_chunks", ["milvus_id"])


def downgrade() -> None:
    op.drop_index("ix_knowledge_chunks_milvus", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_task", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_kb", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_tenant", table_name="knowledge_chunks")
    op.drop_table("knowledge_chunks")
