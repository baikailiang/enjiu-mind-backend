"""AI 安全策略表。

Revision ID: 0089_security_policy
Revises: 0088_plugin_market
Create Date: 2026-11-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0089_security_policy"
down_revision: str = "0088_plugin_market"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "security_policies",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("settings_json", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
        sa.UniqueConstraint("tenant_id", "scope", "target_id",
                            name="uq_security_policy_tenant_scope_target"),
    )
    op.create_index("ix_security_policies_tenant_id", "security_policies", ["tenant_id"])

    op.create_table(
        "security_policy_audits",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("target_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("before_json", sa.Text(), nullable=False),
        sa.Column("after_json", sa.Text(), nullable=False),
        sa.Column("diff_json", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
    )
    op.create_index("ix_security_policy_audits_tenant_id",
                    "security_policy_audits", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_security_policy_audits_tenant_id",
                  table_name="security_policy_audits")
    op.drop_table("security_policy_audits")
    op.drop_index("ix_security_policies_tenant_id", table_name="security_policies")
    op.drop_table("security_policies")