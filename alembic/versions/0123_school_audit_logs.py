"""Create school admin management audit log table."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0123_school_audit_logs"
down_revision = "0122_drop_permission_audit"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "school_audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("actor_name", sa.String(64), nullable=False, server_default=""),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_type", sa.String(32), nullable=False, server_default=""),
        sa.Column("target_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("target_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("related_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("result", sa.String(16), nullable=False, server_default="成功"),
        sa.Column("detail_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_school_audit_tenant_created", "school_audit_logs", ["tenant_id", "created_at"])
    op.create_index(
        "ix_school_audit_tenant_category", "school_audit_logs", ["tenant_id", "category", "created_at"]
    )
    op.create_index(
        "ix_school_audit_tenant_actor", "school_audit_logs", ["tenant_id", "actor_id", "created_at"]
    )


def downgrade():
    op.drop_index("ix_school_audit_tenant_actor", table_name="school_audit_logs")
    op.drop_index("ix_school_audit_tenant_category", table_name="school_audit_logs")
    op.drop_index("ix_school_audit_tenant_created", table_name="school_audit_logs")
    op.drop_table("school_audit_logs")
