"""模型 × 角色 的使用授权（独立功能切片）。

新增 `model_role_grants`：只记录本校把模型开放给了哪些外部角色。
角色由外部学校系统提供，`role_ref` 是那边的稳定标识，`role_name` 是名称快照。
不回填：上线初始所有角色均为未授权。

Revision ID: 0111_model_role_grants
Revises: 0110_drop_model_management_permissions
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0111_model_role_grants"
down_revision: str = "0110_drop_model_management_permissions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_role_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("model_id", sa.Integer(), nullable=False),
        sa.Column("role_ref", sa.String(128), nullable=False),
        sa.Column(
            "role_name", sa.String(128), nullable=False, server_default=""
        ),
        sa.Column("granted_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "tenant_id", "model_id", "role_ref", name="uq_model_role_grant"
        ),
    )
    op.create_index("ix_model_role_grants_tenant", "model_role_grants", ["tenant_id"])
    op.create_index("ix_model_role_grants_model", "model_role_grants", ["model_id"])


def downgrade() -> None:
    op.drop_index("ix_model_role_grants_model", table_name="model_role_grants")
    op.drop_index("ix_model_role_grants_tenant", table_name="model_role_grants")
    op.drop_table("model_role_grants")
