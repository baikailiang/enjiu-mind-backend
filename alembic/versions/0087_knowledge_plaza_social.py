"""知识广场互动、审核与文档热度。

Revision ID: 0087_knowledge_plaza_social
Revises: 0086_knowledge_plaza_cover_audit
Create Date: 2026-11-18
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0087_knowledge_plaza_social"
down_revision: str = "0086_knowledge_plaza_cover_audit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "knowledge_plaza_entries",
        sa.Column("like_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "knowledge_plaza_entries",
        sa.Column(
            "favorite_count", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "knowledge_plaza_entries",
        sa.Column("comment_count", sa.Integer(), nullable=False, server_default="0"),
    )

    op.create_table(
        "knowledge_plaza_reactions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("user_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kb_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "user_id", "kb_id", "kind", name="uq_knowledge_plaza_reaction"
        ),
    )
    op.create_index(
        "ix_knowledge_plaza_reaction_kb",
        "knowledge_plaza_reactions",
        ["kb_id", "kind"],
    )

    op.create_table(
        "knowledge_plaza_comments",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kb_id", sa.Integer(), nullable=False, index=True),
        sa.Column("user_id", sa.Integer(), nullable=False, index=True),
        sa.Column("content", sa.String(length=2000), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_knowledge_plaza_comment_kb",
        "knowledge_plaza_comments",
        ["kb_id", "created_at"],
    )

    op.create_table(
        "knowledge_plaza_doc_stats",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kb_id", sa.Integer(), nullable=False, index=True),
        sa.Column("task_id", sa.String(length=32), nullable=False, index=True),
        sa.Column("view_count", sa.Integer(), nullable=False, server_default="0"),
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
        sa.UniqueConstraint(
            "kb_id", "task_id", name="uq_knowledge_plaza_doc_stat"
        ),
    )
    op.create_index(
        "ix_knowledge_plaza_doc_stat_hot",
        "knowledge_plaza_doc_stats",
        ["view_count", "updated_at"],
    )

    op.create_table(
        "knowledge_plaza_views",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("user_id", sa.Integer(), nullable=False, index=True),
        sa.Column("kb_id", sa.Integer(), nullable=False, index=True),
        sa.Column("view_count", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column(
            "last_viewed_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("user_id", "kb_id", name="uq_knowledge_plaza_view"),
    )
    op.create_index(
        "ix_knowledge_plaza_view_user",
        "knowledge_plaza_views",
        ["tenant_id", "user_id", "last_viewed_at"],
    )


def downgrade() -> None:
    op.drop_table("knowledge_plaza_views")
    op.drop_table("knowledge_plaza_doc_stats")
    op.drop_table("knowledge_plaza_comments")
    op.drop_table("knowledge_plaza_reactions")
    op.drop_column("knowledge_plaza_entries", "comment_count")
    op.drop_column("knowledge_plaza_entries", "favorite_count")
    op.drop_column("knowledge_plaza_entries", "like_count")
