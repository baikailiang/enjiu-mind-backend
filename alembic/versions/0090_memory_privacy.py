"""用户级记忆隐私开关。

Revision ID: 0090_memory_privacy
Revises: 0089_security_policy
Create Date: 2026-11-24
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0090_memory_privacy"
down_revision: str = "0089_security_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_capture_settings",
        sa.Column("memory_recall_enabled", sa.Boolean(), nullable=False,
                  server_default=sa.text("1")),
    )
    op.add_column(
        "user_capture_settings",
        sa.Column("memory_capture_enabled", sa.Boolean(), nullable=False,
                  server_default=sa.text("1")),
    )


def downgrade() -> None:
    op.drop_column("user_capture_settings", "memory_capture_enabled")
    op.drop_column("user_capture_settings", "memory_recall_enabled")