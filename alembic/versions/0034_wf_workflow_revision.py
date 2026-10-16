"""工作流草稿修订号：`wf_workflows.revision`。

背景：保存草稿是**整份覆盖**（`PATCH /workflows/{id}` 带整份 graph_dsl）。两个页面
（或多个标签页）同时开着时，旧页面内存里是过期快照 —— 它一保存就把别人的改动整份写回去，
而且是**静默**的：用户只会发现「我刚加的全局变量 / 节点没了」。

本次加一个草稿修订号：草稿被改一次 +1；前端保存时回传「我基于哪一版」，对不上就 409 拦下，
让用户先刷新再改。存量行补默认值 0，不影响任何既有数据。

Revision ID: 0034_wf_workflow_revision
Revises: 0033_kg_alignment_candidates
Create Date: 2026-10-15
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0034_wf_workflow_revision"
down_revision: str = "0033_kg_alignment_candidates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_workflows",
        sa.Column(
            "revision", sa.Integer(), nullable=False, server_default="0",
            comment=(
                "草稿修订号：草稿被改一次 +1。前端保存时回传「我基于哪一版」，"
                "对不上说明别处已改过（典型：另一个标签页拿着旧内容），后端拦下不让覆盖"
            ),
        ),
    )


def downgrade() -> None:
    op.drop_column("wf_workflows", "revision")
