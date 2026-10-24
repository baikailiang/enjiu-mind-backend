"""应用访问令牌明文（允许管理员再次查看）。

Revision ID: 0045_app_token_plain
Revises: 0044_app_daily_quota
Create Date: 2026-10-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0045_app_token_plain"
down_revision: str = "0044_app_daily_quota"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_workflow_apps",
        sa.Column(
            "access_token_plain",
            sa.String(length=128),
            nullable=True,
            comment="访问令牌明文（仅管理员可见）",
        ),
    )


def downgrade() -> None:
    op.drop_column("wf_workflow_apps", "access_token_plain")
