"""任务模型选择：记录模型中心的大模型 id / 名称快照。

Revision ID: 0079_agent_task_model_selection
Revises: 0078_agent_task_threads
Create Date: 2026-11-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0079_agent_task_model_selection"
down_revision: str = "0078_agent_task_threads"
branch_labels = None
depends_on = None

_TABLE = "agent_tasks"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    columns = _columns()
    if "model_id" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "model_id",
                sa.Integer(),
                nullable=True,
                comment="模型中心选择的大模型 id",
            ),
        )
    indexes = {
        index["name"]
        for index in sa.inspect(op.get_bind()).get_indexes(_TABLE)
    }
    if "ix_agent_tasks_model_id" not in indexes:
        op.create_index("ix_agent_tasks_model_id", _TABLE, ["model_id"])
    if "model_name" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "model_name",
                sa.String(length=128),
                nullable=True,
                comment="创建时的模型名快照",
            ),
        )


def downgrade() -> None:
    columns = _columns()
    if "model_name" in columns:
        op.drop_column(_TABLE, "model_name")
    indexes = {
        index["name"]
        for index in sa.inspect(op.get_bind()).get_indexes(_TABLE)
    }
    if "ix_agent_tasks_model_id" in indexes:
        op.drop_index("ix_agent_tasks_model_id", table_name=_TABLE)
    if "model_id" in columns:
        op.drop_column(_TABLE, "model_id")
