"""任务产物索引：引擎工作区文件回传到对象存储。

Revision ID: 0074_agent_task_artifacts
Revises: 0073_agent_task_events
Create Date: 2026-11-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0074_agent_task_artifacts"
down_revision: str = "0073_agent_task_events"
branch_labels = None
depends_on = None

_TABLE = "agent_task_artifacts"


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
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("mime", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("storage_key", sa.String(length=512), nullable=False),
        sa.Column("source_path", sa.String(length=512), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "task_id", "source_path", name="uq_agent_task_artifact_source"
        ),
    )
    op.create_index("ix_agent_task_artifacts_task_id", _TABLE, ["task_id"])
    op.create_index("ix_agent_task_artifacts_tenant_id", _TABLE, ["tenant_id"])


def downgrade() -> None:
    if _TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table(_TABLE)
