"""工作流发布应用：固定已发布版本与独立使用入口。

Revision ID: 0042_workflow_apps
Revises: 0041_run_payload_scope
Create Date: 2026-10-22
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0042_workflow_apps"
down_revision: str = "0041_run_payload_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wf_workflow_apps",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("workflow_id", sa.Integer(), nullable=False, comment="来源工作流"),
        sa.Column("version_id", sa.Integer(), nullable=False, comment="固定发布版本行 ID"),
        sa.Column("version", sa.Integer(), nullable=False, comment="固定发布版本号"),
        sa.Column("name", sa.String(length=128), nullable=False, comment="应用名称"),
        sa.Column("slug", sa.String(length=64), nullable=False, comment="访问路径标识"),
        sa.Column("description", sa.Text(), nullable=False, comment="应用说明"),
        sa.Column("icon", sa.String(length=32), nullable=False, server_default="🧩", comment="应用图标"),
        sa.Column(
            "access_mode",
            sa.String(length=16),
            nullable=False,
            server_default="tenant",
            comment="访问方式：第一版 tenant",
        ),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default="1", comment="是否启用"),
        sa.Column("created_by", sa.Integer(), nullable=False, comment="创建人"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("slug", name="uq_wf_workflow_app_slug"),
        comment="工作流发布应用",
    )
    op.create_index(
        "ix_wf_workflow_apps_tenant",
        "wf_workflow_apps",
        ["tenant_id", "is_enabled", "created_at"],
    )
    op.create_index(
        "ix_wf_workflow_apps_workflow",
        "wf_workflow_apps",
        ["workflow_id", "is_enabled"],
    )


def downgrade() -> None:
    op.drop_index("ix_wf_workflow_apps_workflow", table_name="wf_workflow_apps")
    op.drop_index("ix_wf_workflow_apps_tenant", table_name="wf_workflow_apps")
    op.drop_table("wf_workflow_apps")
