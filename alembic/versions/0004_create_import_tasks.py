"""create knowledge_import_tasks table

Revision ID: 0004_create_import_tasks
Revises: 0003_update_knowledge_bases
Create Date: 2026-08-24

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_create_import_tasks"
down_revision: Union[str, None] = "0003_update_knowledge_bases"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "knowledge_import_tasks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("task_id", sa.String(length=32), nullable=False, comment="任务标识"),
        sa.Column("batch_id", sa.String(length=32), nullable=False, comment="批次标识（同一次提交共用）"),
        sa.Column("kb_id", sa.Integer(), nullable=False, comment="所属知识库 ID"),
        sa.Column("filename", sa.String(length=255), nullable=False, comment="原始文件名"),
        sa.Column("file_size", sa.BigInteger(), nullable=False, server_default="0", comment="文件大小（字节）"),
        sa.Column("source_path", sa.String(length=512), nullable=False, server_default="", comment="上传文件落盘路径"),
        sa.Column("output_dir", sa.String(length=512), nullable=False, server_default="", comment="解析输出目录"),
        sa.Column("config", sa.Text(), nullable=False, comment="解析与索引配置（JSON 字符串）"),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
            comment="任务状态：pending/processing/success/failed",
        ),
        sa.Column("error_message", sa.Text(), nullable=True, comment="失败原因"),
        sa.Column("markdown_path", sa.String(length=512), nullable=True, comment="解析产出的 Markdown 路径"),
        sa.Column("image_paths", sa.Text(), nullable=False, comment="解析产出的图片路径列表（JSON 数组）"),
        sa.Column("started_at", sa.DateTime(), nullable=True, comment="开始处理时间"),
        sa.Column("finished_at", sa.DateTime(), nullable=True, comment="结束时间（成功或失败）"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        comment="知识文档导入任务",
    )
    op.create_index("ix_knowledge_import_tasks_task_id", "knowledge_import_tasks", ["task_id"], unique=True)
    op.create_index("ix_knowledge_import_tasks_batch_id", "knowledge_import_tasks", ["batch_id"])
    op.create_index("ix_knowledge_import_tasks_kb_id", "knowledge_import_tasks", ["kb_id"])
    op.create_index("ix_knowledge_import_tasks_status", "knowledge_import_tasks", ["status"])


def downgrade() -> None:
    op.drop_index("ix_knowledge_import_tasks_status", table_name="knowledge_import_tasks")
    op.drop_index("ix_knowledge_import_tasks_kb_id", table_name="knowledge_import_tasks")
    op.drop_index("ix_knowledge_import_tasks_batch_id", table_name="knowledge_import_tasks")
    op.drop_index("ix_knowledge_import_tasks_task_id", table_name="knowledge_import_tasks")
    op.drop_table("knowledge_import_tasks")
