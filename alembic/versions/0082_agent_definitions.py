"""可执行智能体定义注册表。

Revision ID: 0082_agent_definitions
Revises: 0081_agent_task_team_state
Create Date: 2026-11-16
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0082_agent_definitions"
down_revision: str = "0081_agent_task_team_state"
branch_labels = None
depends_on = None

_TABLE = "agent_definitions"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if _TABLE in _tables():
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("role", sa.String(80), nullable=False, server_default=""),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.String(32), nullable=False, server_default=""),
        sa.Column("system_prompt", sa.Text(), nullable=False),
        sa.Column("model_id", sa.Integer(), nullable=True),
        sa.Column("max_tokens", sa.Integer(), nullable=True),
        sa.Column("reasoning_effort", sa.String(16), nullable=False, server_default=""),
        sa.Column("tools_json", sa.Text(), nullable=False),
        sa.Column("write_scopes_json", sa.Text(), nullable=False),
        sa.Column("read_only", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("output_contract_json", sa.Text(), nullable=False),
        sa.Column("team_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_agent_definitions_slug"),
    )
    op.create_index(
        "ix_agent_definitions_tenant_status",
        _TABLE,
        ["tenant_id", "status"],
    )


def downgrade() -> None:
    if _TABLE in _tables():
        op.drop_index("ix_agent_definitions_tenant_status", table_name=_TABLE)
        op.drop_table(_TABLE)
