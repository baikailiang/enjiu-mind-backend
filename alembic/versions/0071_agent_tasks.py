"""通用智能体任务表。

Revision ID: 0071_agent_tasks
Revises: 0070_kb_captures
Create Date: 2026-11-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0071_agent_tasks"
down_revision: str = "0070_kb_captures"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return name in set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _has_table("agent_tasks"):
        return
    op.create_table(
        "agent_tasks",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("input_text", sa.Text(), nullable=False),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="queued"
        ),
        sa.Column(
            "permission_mode",
            sa.String(length=16),
            nullable=False,
            server_default="default",
        ),
        sa.Column("engine_instance_id", sa.Integer(), nullable=True),
        sa.Column(
            "engine_agent_id",
            sa.String(length=128),
            nullable=False,
            server_default="task-agent",
        ),
        sa.Column("engine_run_id", sa.String(length=128), nullable=True),
        sa.Column("engine_session_id", sa.String(length=128), nullable=True),
        sa.Column("plan_json", sa.Text(), nullable=False),
        sa.Column("tools_json", sa.Text(), nullable=False),
        sa.Column("result_text", sa.Text(), nullable=True),
        sa.Column("error_message", sa.String(length=1000), nullable=True),
        sa.Column("usage_json", sa.Text(), nullable=False),
        sa.Column("client_request_id", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            "user_id", "client_request_id", name="uq_agent_task_user_client"
        ),
    )
    op.create_index("ix_agent_tasks_tenant_id", "agent_tasks", ["tenant_id"])
    op.create_index("ix_agent_tasks_user_id", "agent_tasks", ["user_id"])
    op.create_index("ix_agent_tasks_status", "agent_tasks", ["status"])
    op.create_index(
        "ix_agent_tasks_engine_run_id", "agent_tasks", ["engine_run_id"], unique=True
    )
    op.create_index(
        "ix_agent_tasks_tenant_updated", "agent_tasks", ["tenant_id", "updated_at"]
    )
    op.create_index(
        "ix_agent_tasks_user_updated", "agent_tasks", ["user_id", "updated_at"]
    )


def downgrade() -> None:
    op.drop_table("agent_tasks")
