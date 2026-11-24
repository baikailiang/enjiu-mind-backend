"""任务待决输入：审批/ask_user 请求快照。

Revision ID: 0075_agent_task_pending_input
Revises: 0074_agent_task_artifacts
Create Date: 2026-11-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0075_agent_task_pending_input"
down_revision: str = "0074_agent_task_artifacts"
branch_labels = None
depends_on = None

_TABLE = "agent_tasks"


def upgrade() -> None:
    columns = {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    }
    if "pending_input_json" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "pending_input_json",
                sa.Text(),
                nullable=True,
                comment="等待用户确认/回答的请求快照",
            ),
        )


def downgrade() -> None:
    columns = {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    }
    if "pending_input_json" in columns:
        op.drop_column(_TABLE, "pending_input_json")
