"""应用每日运行上限。

Revision ID: 0044_app_daily_quota
Revises: 0043_app_tokens_audit
Create Date: 2026-10-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0044_app_daily_quota"
down_revision: str = "0043_app_tokens_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_workflow_apps",
        sa.Column(
            "daily_run_limit",
            sa.Integer(),
            nullable=False,
            server_default="0",
            comment="每日运行上限，0=不限制",
        ),
    )


def downgrade() -> None:
    op.drop_column("wf_workflow_apps", "daily_run_limit")
