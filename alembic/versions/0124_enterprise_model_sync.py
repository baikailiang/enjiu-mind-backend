"""Add enterprise model sync mapping and authorization lease fields."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0124_enterprise_model_sync"
down_revision = "0123_school_audit_logs"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "ai_models",
        sa.Column("external_model_id", sa.String(64), nullable=True, comment="企业端模型标识"),
    )
    op.create_index("ix_ai_models_external_model_id", "ai_models", ["external_model_id"])
    op.add_column(
        "model_tenant_access",
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True, comment="企业端模型授权同步租约到期时间"),
    )
    op.create_table(
        "school_model_sync_states",
        sa.Column("tenant_id", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_synced_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(500), nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    op.drop_table("school_model_sync_states")
    op.drop_column("model_tenant_access", "lease_expires_at")
    op.drop_index("ix_ai_models_external_model_id", table_name="ai_models")
    op.drop_column("ai_models", "external_model_id")
