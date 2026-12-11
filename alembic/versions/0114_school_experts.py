"""学校专家：配置表 + 角色开放表。

专家 = 名称 / 来源 / 说明 / 指令 / 一个技能引用 / 一个知识库引用；
启停与角色开放独立于引用资源自身状态。

Revision ID: 0114_school_experts
Revises: 0113_school_connectors
Create Date: 2026-12-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0114_school_experts"
down_revision: str = "0113_school_connectors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "school_experts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column(
            "source", sa.String(16), nullable=False, server_default="local"
        ),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("skill_pack_id", sa.Integer(), nullable=True),
        sa.Column("knowledge_base_id", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "name", name="uq_school_expert_name"),
    )
    op.create_index("ix_school_experts_tenant", "school_experts", ["tenant_id"])

    op.create_table(
        "school_expert_role_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("expert_id", sa.Integer(), nullable=False),
        sa.Column("role_ref", sa.String(128), nullable=False),
        sa.Column("role_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("granted", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("granted_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "tenant_id", "expert_id", "role_ref", name="uq_expert_role_grant"
        ),
    )
    op.create_index(
        "ix_expert_role_grants_tenant", "school_expert_role_grants", ["tenant_id"]
    )
    op.create_index(
        "ix_expert_role_grants_expert", "school_expert_role_grants", ["expert_id"]
    )


def downgrade() -> None:
    op.drop_index(
        "ix_expert_role_grants_expert", table_name="school_expert_role_grants"
    )
    op.drop_index(
        "ix_expert_role_grants_tenant", table_name="school_expert_role_grants"
    )
    op.drop_table("school_expert_role_grants")
    op.drop_index("ix_school_experts_tenant", table_name="school_experts")
    op.drop_table("school_experts")
