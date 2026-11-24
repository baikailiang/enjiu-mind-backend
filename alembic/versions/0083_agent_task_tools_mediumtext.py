"""任务工具时间线扩容为 MEDIUMTEXT。

Revision ID: 0083_agent_task_tools_mediumtext
Revises: 0082_agent_definitions
Create Date: 2026-11-16
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision: str = "0083_agent_task_tools_mediumtext"
down_revision: str = "0082_agent_definitions"
branch_labels = None
depends_on = None

_TABLE = "agent_tasks"


def upgrade() -> None:
    op.alter_column(
        _TABLE,
        "tools_json",
        existing_type=sa.Text(),
        type_=mysql.MEDIUMTEXT(),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        _TABLE,
        "tools_json",
        existing_type=mysql.MEDIUMTEXT(),
        type_=sa.Text(),
        existing_nullable=False,
    )
