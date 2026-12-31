"""Drop the school admin permission audit table."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0122_drop_permission_audit"
down_revision = "0121_school_library_drop_processing_status"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_table("permission_audit")


def downgrade():
    op.create_table(
        "permission_audit",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("target", sa.String(255), nullable=False, server_default=""),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_permission_audit_tenant_id", "permission_audit", ["tenant_id"])
    op.create_index("ix_permission_audit_actor_id", "permission_audit", ["actor_id"])
    op.create_index("ix_permission_audit_action", "permission_audit", ["action"])
    op.create_index("ix_permission_audit_created_at", "permission_audit", ["created_at"])
