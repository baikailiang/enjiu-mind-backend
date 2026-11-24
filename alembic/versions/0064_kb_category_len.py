"""知识库分类名称长度对齐分类目录。

Revision ID: 0064_kb_category_len
Revises: 0063_kb_category_tree
Create Date: 2026-11-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0064_kb_category_len"
down_revision: str = "0063_kb_category_tree"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"]: column for column in inspector.get_columns("knowledge_bases")}
    column = columns.get("category")
    if column is None:
        return
    if getattr(column.get("type"), "length", None) == 64:
        return
    op.alter_column(
        "knowledge_bases",
        "category",
        existing_type=sa.String(length=32),
        type_=sa.String(length=64),
        existing_nullable=True,
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("knowledge_bases")}
    if "category" not in columns:
        return
    op.alter_column(
        "knowledge_bases",
        "category",
        existing_type=sa.String(length=64),
        type_=sa.String(length=32),
        existing_nullable=True,
    )
