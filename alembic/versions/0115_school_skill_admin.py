"""技能管理：版本记录 + 角色开放。

技能包本体复用 `skill_packs`；本迁移只补历史版本（当前启用版本）与角色开放。

Revision ID: 0115_school_skill_admin
Revises: 0114_school_experts
Create Date: 2026-12-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0115_school_skill_admin"
down_revision: str = "0114_school_experts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "school_skill_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("skill_pack_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column(
            "imported_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="0"),
        sa.UniqueConstraint(
            "tenant_id", "skill_pack_id", "version", name="uq_skill_version"
        ),
    )
    op.create_index("ix_school_skill_versions_tenant", "school_skill_versions", ["tenant_id"])
    op.create_index(
        "ix_school_skill_versions_pack", "school_skill_versions", ["skill_pack_id"]
    )

    op.create_table(
        "school_skill_role_grants",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("skill_pack_id", sa.Integer(), nullable=False),
        sa.Column("role_ref", sa.String(128), nullable=False),
        sa.Column("role_name", sa.String(128), nullable=False, server_default=""),
        sa.Column("granted", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("granted_by", sa.Integer(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "tenant_id", "skill_pack_id", "role_ref", name="uq_skill_role_grant"
        ),
    )
    op.create_index("ix_skill_role_grants_tenant", "school_skill_role_grants", ["tenant_id"])
    op.create_index(
        "ix_skill_role_grants_pack", "school_skill_role_grants", ["skill_pack_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_skill_role_grants_pack", table_name="school_skill_role_grants")
    op.drop_index("ix_skill_role_grants_tenant", table_name="school_skill_role_grants")
    op.drop_table("school_skill_role_grants")
    op.drop_index("ix_school_skill_versions_pack", table_name="school_skill_versions")
    op.drop_index("ix_school_skill_versions_tenant", table_name="school_skill_versions")
    op.drop_table("school_skill_versions")
