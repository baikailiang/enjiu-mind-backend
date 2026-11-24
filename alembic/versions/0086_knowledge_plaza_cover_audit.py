"""知识广场封面与治理审计。

Revision ID: 0086_knowledge_plaza_cover_audit
Revises: 0085_knowledge_plaza
Create Date: 2026-11-18
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0086_knowledge_plaza_cover_audit"
down_revision: str = "0085_knowledge_plaza"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "knowledge_plaza_entries",
        sa.Column("cover_storage_key", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "knowledge_plaza_entries",
        sa.Column("cover_mime", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "knowledge_plaza_entries",
        sa.Column("cover_updated_at", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "knowledge_plaza_audit",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kb_id", sa.Integer(), nullable=False, index=True),
        sa.Column("action", sa.String(length=32), nullable=False, index=True),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("reason", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("before_status", sa.String(length=16), nullable=True),
        sa.Column("after_status", sa.String(length=16), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
            index=True,
        ),
    )
    op.create_index(
        "ix_knowledge_plaza_audit_tenant",
        "knowledge_plaza_audit",
        ["tenant_id", "created_at"],
    )
    op.create_index(
        "ix_knowledge_plaza_audit_kb",
        "knowledge_plaza_audit",
        ["kb_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_table("knowledge_plaza_audit")
    op.drop_column("knowledge_plaza_entries", "cover_updated_at")
    op.drop_column("knowledge_plaza_entries", "cover_mime")
    op.drop_column("knowledge_plaza_entries", "cover_storage_key")
