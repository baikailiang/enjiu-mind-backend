"""任务 Team 状态：成员和共享任务板快照。

Revision ID: 0081_agent_task_team_state
Revises: 0080_agent_task_team
Create Date: 2026-11-13
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0081_agent_task_team_state"
down_revision: str = "0080_agent_task_team"
branch_labels = None
depends_on = None

_TABLE = "agent_tasks"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if "team_state_json" not in _columns():
        op.add_column(_TABLE, sa.Column("team_state_json", sa.Text(), nullable=True))


def downgrade() -> None:
    if "team_state_json" in _columns():
        op.drop_column(_TABLE, "team_state_json")
