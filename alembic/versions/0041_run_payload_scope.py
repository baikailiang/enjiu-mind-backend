"""运行记录正文数据范围（知识库 / 上传文件）。

Revision ID: 0041_run_payload_scope
Revises: 0040_copilot_p1_p2
Create Date: 2026-10-22
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0041_run_payload_scope"
down_revision: str = "0040_copilot_p1_p2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_workflow_runs",
        sa.Column(
            "payload_scope_json",
            sa.JSON(),
            nullable=True,
            comment="运行正文数据范围：kb_ids / asset_ids",
        ),
    )


def downgrade() -> None:
    op.drop_column("wf_workflow_runs", "payload_scope_json")
