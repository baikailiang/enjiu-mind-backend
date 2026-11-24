"""发布记录增加词表快照：`kg_ontology_release.snapshot`。

Revision ID: 0059_kg_release_snapshot
Revises: 0058_kg_skill_concept_link
Create Date: 2026-11-03

背景：只看指纹只能回答「有没有变」，无法告诉页面「哪些词条新增/修改/删除了」。
发布时把当次词表按稳定键存一份 JSON 快照，状态接口就能做精确差集。历史发布
没有快照，状态接口会退化为指纹比对吧，并明确标记 `diff_available=false`。
幂等添加列。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0059_kg_release_snapshot"
down_revision: str = "0058_kg_skill_concept_link"
branch_labels = None
depends_on = None

_TABLE = "kg_ontology_release"
_COLUMN = "snapshot"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN in columns:
        return
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.Text(), nullable=True,
                  comment="发布时的词表快照（JSON 文本，用于精确比对未发布变更）"),
    )
    op.execute(
        sa.text(
            f"UPDATE {_TABLE} SET {_COLUMN} = '{{}}' "
            f"WHERE {_COLUMN} IS NULL"
        )
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN in columns:
        op.drop_column(_TABLE, _COLUMN)
