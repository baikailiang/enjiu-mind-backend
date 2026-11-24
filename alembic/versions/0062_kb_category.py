"""知识库分类。

Revision ID: 0062_kb_category
Revises: 0061_knowledge_folders
Create Date: 2026-11-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0062_kb_category"
down_revision: str = "0061_knowledge_folders"
branch_labels = None
depends_on = None

_TABLE = "knowledge_bases"
_COLUMN = "category"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN in columns:
        return
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.String(length=32), nullable=True, comment="知识库分类"),
    )
    op.create_index("ix_knowledge_bases_category", _TABLE, [_COLUMN])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN not in columns:
        return
    op.drop_index("ix_knowledge_bases_category", table_name=_TABLE)
    op.drop_column(_TABLE, _COLUMN)
