"""插件市场：安装记录与索引快照。

Revision ID: 0088_plugin_market
Revises: 0087_knowledge_plaza_social
Create Date: 2026-11-21
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0088_plugin_market"
down_revision: str = "0087_knowledge_plaza_social"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plugin_installations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("engine_instance_id", sa.Integer(), nullable=True),
        sa.Column("engine_base_url", sa.String(length=512), nullable=False,
                  server_default=""),
        sa.Column("plugin_name", sa.String(length=214), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="install"),
        sa.Column("source_type", sa.String(length=16), nullable=False, server_default="npm"),
        sa.Column("source_url", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("source_commit", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("source_ref", sa.String(length=512), nullable=False, server_default=""),
        sa.Column("install_scope", sa.String(length=16), nullable=False,
                  server_default="tenant"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("stage", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("engine_job_id", sa.String(length=64), nullable=True),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("rollback_version", sa.String(length=64), nullable=True),
        sa.Column("requested_by", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("approved_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_plugin_installations_tenant_id", "plugin_installations",
                    ["tenant_id"])
    op.create_index("ix_plugin_installations_engine_instance_id",
                    "plugin_installations", ["engine_instance_id"])
    op.create_index("ix_plugin_installations_status", "plugin_installations", ["status"])

    op.create_table(
        "plugin_catalog_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("bundle_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("index_hash", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(),
                  nullable=False),
    )


def downgrade() -> None:
    op.drop_table("plugin_catalog_snapshots")
    op.drop_index("ix_plugin_installations_status", table_name="plugin_installations")
    op.drop_index("ix_plugin_installations_engine_instance_id",
                  table_name="plugin_installations")
    op.drop_index("ix_plugin_installations_tenant_id", table_name="plugin_installations")
    op.drop_table("plugin_installations")
