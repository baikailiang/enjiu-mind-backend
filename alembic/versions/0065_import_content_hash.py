"""导入任务增加内容哈希（重复文档去重）。

Revision ID: 0065_import_content_hash
Revises: 0064_kb_category_len
Create Date: 2026-11-05
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0065_import_content_hash"
down_revision: str = "0064_kb_category_len"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("knowledge_import_tasks")}
    if "content_hash" in columns:
        return
    op.add_column(
        "knowledge_import_tasks",
        sa.Column(
            "content_hash",
            sa.String(length=64),
            nullable=True,
            comment="原文件 SHA-256（导入去重）",
        ),
    )
    op.create_index(
        "ix_knowledge_import_tasks_content_hash",
        "knowledge_import_tasks",
        ["content_hash"],
        unique=False,
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("knowledge_import_tasks")}
    if "content_hash" not in columns:
        return
    op.drop_index(
        "ix_knowledge_import_tasks_content_hash",
        table_name="knowledge_import_tasks",
    )
    op.drop_column("knowledge_import_tasks", "content_hash")
