"""知识广场：发布状态与关注关系。

Revision ID: 0085_knowledge_plaza
Revises: 0084_agent_task_attachments
Create Date: 2026-11-18
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0085_knowledge_plaza"
down_revision: str = "0084_agent_task_attachments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_plaza_entries",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kb_id", sa.Integer(), nullable=False, index=True),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="hidden",
        ),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("tags_json", sa.Text(), nullable=False),
        sa.Column(
            "featured_weight", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("published_by", sa.Integer(), nullable=True),
        sa.Column("view_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("follow_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("kb_id", name="uq_knowledge_plaza_kb"),
    )
    op.create_index(
        "ix_knowledge_plaza_tenant_status",
        "knowledge_plaza_entries",
        ["tenant_id", "status"],
    )
    op.create_index(
        "ix_knowledge_plaza_published",
        "knowledge_plaza_entries",
        ["published_at"],
    )
    op.create_index(
        "ix_knowledge_plaza_featured",
        "knowledge_plaza_entries",
        ["featured_weight"],
    )

    op.create_table(
        "knowledge_plaza_follows",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("user_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kb_id", sa.Integer(), nullable=False, index=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("user_id", "kb_id", name="uq_knowledge_plaza_follow"),
    )
    op.create_index(
        "ix_knowledge_plaza_follow_kb",
        "knowledge_plaza_follows",
        ["kb_id"],
    )
    op.create_index(
        "ix_knowledge_plaza_follow_user",
        "knowledge_plaza_follows",
        ["tenant_id", "user_id"],
    )


def downgrade() -> None:
    op.drop_table("knowledge_plaza_follows")
    op.drop_table("knowledge_plaza_entries")
