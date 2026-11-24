"""任务事件表：SSE 回放与断线续传。

Revision ID: 0073_agent_task_events
Revises: 0072_agent_engine_purpose
Create Date: 2026-11-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0073_agent_task_events"
down_revision: str = "0072_agent_engine_purpose"
branch_labels = None
depends_on = None

_TABLE = "agent_task_events"


def _has_table(name: str) -> bool:
    return name in set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.String(length=128), nullable=False),
        sa.Column("engine_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("type", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "task_id",
            "run_id",
            "engine_seq",
            "type",
            name="uq_agent_task_event_engine",
        ),
    )
    op.create_index("ix_agent_task_events_task_id", _TABLE, ["task_id"])
    op.create_index("ix_agent_task_events_tenant_id", _TABLE, ["tenant_id"])
    op.create_index("ix_agent_task_events_run_id", _TABLE, ["run_id"])
    op.create_index(
        "ix_agent_task_events_task_id_id", _TABLE, ["task_id", "id"]
    )


def downgrade() -> None:
    if _TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table(_TABLE)
