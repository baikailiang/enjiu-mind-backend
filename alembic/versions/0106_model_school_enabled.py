"""企业模型增加「学校侧启用」标记。

这个项目只有学校端：企业模型由平台授权给学校后，**学校自己**决定是否启用，
与平台全局启停、企业授权互相独立。`model_tenant_access` 加一列
`school_enabled`（默认启用）；实际可用 = 平台启用 && 授权有效 && 本校启用。

Revision ID: 0106_model_school_enabled
Revises: 0105_model_access
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0106_model_school_enabled"
down_revision: str = "0105_model_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "model_tenant_access",
        sa.Column(
            "school_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
            comment="学校侧启用；false=本校停用但保留授权",
        ),
    )


def downgrade() -> None:
    op.drop_column("model_tenant_access", "school_enabled")
