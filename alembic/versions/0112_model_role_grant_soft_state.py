"""角色授权撤回改为保留记录：`model_role_grants.granted`。

角色目录尚未接入时，撤回若直接删行，列表里就再也看不到这个角色。
改为置 `granted=0`：记录保留、显示“未授权”，重新开放时再置回 1。

Revision ID: 0112_model_role_grant_soft_state
Revises: 0111_model_role_grants
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0112_model_role_grant_soft_state"
down_revision: str = "0111_model_role_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "model_role_grants",
        sa.Column(
            "granted", sa.Boolean(), nullable=False, server_default="1"
        ),
    )


def downgrade() -> None:
    op.drop_column("model_role_grants", "granted")
