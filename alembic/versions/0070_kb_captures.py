"""浏览器扩展采集：保存记录与用户默认目标。

Revision ID: 0070_kb_captures
Revises: 0069_knowledge_topics
Create Date: 2026-11-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0070_kb_captures"
down_revision: str = "0069_knowledge_topics"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return name in set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if not _has_table("kb_captures"):
        op.create_table(
            "kb_captures",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("kb_id", sa.Integer(), nullable=False),
            sa.Column("task_id", sa.String(length=32), nullable=True),
            sa.Column("client_capture_id", sa.String(length=64), nullable=False),
            sa.Column("capture_type", sa.String(length=16), nullable=False),
            sa.Column("source_url", sa.String(length=2048), nullable=False),
            sa.Column("canonical_url", sa.String(length=2048), nullable=True),
            sa.Column("title", sa.String(length=512), nullable=False),
            sa.Column("author", sa.String(length=255), nullable=True),
            sa.Column("published_at", sa.String(length=64), nullable=True),
            sa.Column("content_hash", sa.String(length=64), nullable=True),
            sa.Column(
                "status", sa.String(length=16), nullable=False, server_default="queued"
            ),
            sa.Column("error_message", sa.String(length=500), nullable=True),
            sa.Column("metadata_json", sa.Text(), nullable=False),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.UniqueConstraint(
                "user_id", "client_capture_id", name="uq_capture_user_client_id"
            ),
        )
        op.create_index("ix_kb_captures_tenant_id", "kb_captures", ["tenant_id"])
        op.create_index("ix_kb_captures_user_id", "kb_captures", ["user_id"])
        op.create_index("ix_kb_captures_kb_id", "kb_captures", ["kb_id"])
        op.create_index("ix_kb_captures_task_id", "kb_captures", ["task_id"])
        op.create_index("ix_kb_captures_status", "kb_captures", ["status"])

    if not _has_table("user_capture_settings"):
        op.create_table(
            "user_capture_settings",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("tenant_id", sa.Integer(), nullable=True),
            sa.Column("default_kb_id", sa.Integer(), nullable=True),
            sa.Column("default_folder_id", sa.Integer(), nullable=True),
            sa.Column(
                "default_visibility",
                sa.String(length=16),
                nullable=False,
                server_default="private",
            ),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.Column(
                "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.UniqueConstraint("user_id", name="uq_capture_settings_user"),
        )
        op.create_index(
            "ix_user_capture_settings_user_id", "user_capture_settings", ["user_id"]
        )
        op.create_index(
            "ix_user_capture_settings_tenant_id",
            "user_capture_settings",
            ["tenant_id"],
        )


def downgrade() -> None:
    op.drop_table("user_capture_settings")
    op.drop_table("kb_captures")
