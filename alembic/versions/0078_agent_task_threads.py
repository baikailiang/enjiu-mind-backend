"""任务多轮线程：thread_id / parent_task_id / turn_index。

Revision ID: 0078_agent_task_threads
Revises: 0077_agent_task_governance
Create Date: 2026-11-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0078_agent_task_threads"
down_revision: str = "0077_agent_task_governance"
branch_labels = None
depends_on = None

_TABLE = "agent_tasks"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def _indexes() -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(_TABLE)}


def upgrade() -> None:
    columns = _columns()
    if "thread_id" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "thread_id",
                sa.Integer(),
                nullable=True,
                comment="多轮线程 id；首轮=自身 id",
            ),
        )
    if "parent_task_id" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "parent_task_id",
                sa.Integer(),
                nullable=True,
                comment="追问的上一轮任务 id",
            ),
        )
    if "turn_index" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "turn_index",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="线程内轮次，从 0 开始",
            ),
        )

    # 存量单轮任务各自成为一个线程
    op.execute(f"UPDATE {_TABLE} SET thread_id = id WHERE thread_id IS NULL")
    op.execute(f"UPDATE {_TABLE} SET turn_index = 0 WHERE turn_index IS NULL")

    indexes = _indexes()
    if "ix_agent_tasks_thread_id" not in indexes:
        op.create_index("ix_agent_tasks_thread_id", _TABLE, ["thread_id"])
    if "ix_agent_tasks_thread_created" not in indexes:
        op.create_index(
            "ix_agent_tasks_thread_created", _TABLE, ["thread_id", "created_at"]
        )


def downgrade() -> None:
    indexes = _indexes()
    if "ix_agent_tasks_thread_created" in indexes:
        op.drop_index("ix_agent_tasks_thread_created", table_name=_TABLE)
    if "ix_agent_tasks_thread_id" in indexes:
        op.drop_index("ix_agent_tasks_thread_id", table_name=_TABLE)
    columns = _columns()
    if "turn_index" in columns:
        op.drop_column(_TABLE, "turn_index")
    if "parent_task_id" in columns:
        op.drop_column(_TABLE, "parent_task_id")
    if "thread_id" in columns:
        op.drop_column(_TABLE, "thread_id")
