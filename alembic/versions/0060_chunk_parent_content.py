"""知识分块增加父块正文。

Revision ID: 0060_chunk_parent_content
Revises: 0059_kg_release_snapshot
Create Date: 2026-11-03

父子检索：子块（段落 / 表格行）参与向量检索，父块（整张表 / 所在小节）
在命中后展开给模型和引用面板。父块正文只落 MySQL，不进 Milvus。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0060_chunk_parent_content"
down_revision: str = "0059_kg_release_snapshot"
branch_labels = None
depends_on = None

_TABLE = "knowledge_chunks"
_COLUMN = "parent_content"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN in columns:
        return
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN,
            sa.Text(),
            nullable=True,
            comment="父块正文：表格整表或所在小节，命中子块后展开",
        ),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN not in columns:
        return
    op.drop_column(_TABLE, _COLUMN)
