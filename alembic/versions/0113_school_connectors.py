"""学校只读连接器：配置表 + 角色开放表。

替代前端原型数据：连接器配置落库、接入测试真实发起、启停与角色授权持久化。

Revision ID: 0113_school_connectors
Revises: 0112_model_role_grant_soft_state
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0113_school_connectors"
down_revision: str = "0112_model_role_grant_soft_state"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "school_connectors",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column(
            "connector_type", sa.String(32), nullable=False,
            server_default="readonly",
        ),
        sa.Column("url", sa.String(1024), nullable=False),
        sa.Column("credential", sa.String(1024), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("last_test_success", sa.Boolean(), nullable=True),
        sa.Column(
            "last_test_message", sa.String(500), nullable=False, server_default=""
        ),
        sa.Column("last_tested_at", sa.DateTime(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "name", name="uq_school_connector_name"),
    )
    op.create_index("ix_school_connectors_tenant", "school_connectors", ["tenant_id"])

    op.create_table(
        "school_connector_role_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("connector_id", sa.Integer(), nullable=False),
        sa.Column("role_ref", sa.String(128), nullable=False),
        sa.Column(
            "role_name", sa.String(128), nullable=False, server_default=""
        ),
        sa.Column("granted", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("granted_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "tenant_id", "connector_id", "role_ref", name="uq_connector_role_grant"
        ),
    )
    op.create_index(
        "ix_connector_role_grants_tenant", "school_connector_role_grants", ["tenant_id"]
    )
    op.create_index(
        "ix_connector_role_grants_connector",
        "school_connector_role_grants",
        ["connector_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_connector_role_grants_connector", table_name="school_connector_role_grants"
    )
    op.drop_index(
        "ix_connector_role_grants_tenant", table_name="school_connector_role_grants"
    )
    op.drop_table("school_connector_role_grants")
    op.drop_index("ix_school_connectors_tenant", table_name="school_connectors")
    op.drop_table("school_connectors")
