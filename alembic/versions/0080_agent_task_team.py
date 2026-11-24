"""任务 Team 配置：记录是否启用 Team 及选中的团队 Agent。

Revision ID: 0080_agent_task_team
Revises: 0079_agent_task_model_selection
Create Date: 2026-11-13
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0080_agent_task_team"
down_revision: str = "0079_agent_task_model_selection"
branch_labels = None
depends_on = None

_TABLE = "agent_tasks"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if "team_json" not in _columns():
        op.add_column(_TABLE, sa.Column("team_json", sa.Text(), nullable=True))


def downgrade() -> None:
    if "team_json" in _columns():
        op.drop_column(_TABLE, "team_json")
