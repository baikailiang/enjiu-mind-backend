"""应用访问令牌、执行身份与运行归属。

Revision ID: 0043_app_tokens_audit
Revises: 0042_workflow_apps
Create Date: 2026-10-22
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0043_app_tokens_audit"
down_revision: str = "0042_workflow_apps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_workflow_apps",
        sa.Column("access_token_hash", sa.String(length=64), nullable=True, comment="访问令牌 SHA-256"),
    )
    op.add_column(
        "wf_workflow_apps",
        sa.Column("access_token_prefix", sa.String(length=16), nullable=True, comment="访问令牌前缀"),
    )
    op.add_column(
        "wf_workflow_apps",
        sa.Column("run_as_user_id", sa.Integer(), nullable=True, comment="应用执行身份用户 ID"),
    )
    op.add_column(
        "wf_workflow_runs",
        sa.Column("app_id", sa.Integer(), nullable=True, comment="来源工作流应用 ID"),
    )
    op.create_index("ix_wf_workflow_runs_app", "wf_workflow_runs", ["app_id"])


def downgrade() -> None:
    op.drop_index("ix_wf_workflow_runs_app", table_name="wf_workflow_runs")
    op.drop_column("wf_workflow_runs", "app_id")
    op.drop_column("wf_workflow_apps", "run_as_user_id")
    op.drop_column("wf_workflow_apps", "access_token_prefix")
    op.drop_column("wf_workflow_apps", "access_token_hash")
