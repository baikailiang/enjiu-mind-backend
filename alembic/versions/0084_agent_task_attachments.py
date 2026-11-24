"""任务附件持久化：附件表与任务关联表。

Revision ID: 0084_agent_task_attachments
Revises: 0083_agent_task_tools_mediumtext
Create Date: 2026-11-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0084_agent_task_attachments"
down_revision: str = "0083_agent_task_tools_mediumtext"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_task_attachments",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False, index=True),
        sa.Column("user_id", sa.Integer(), nullable=False, index=True),
        sa.Column("thread_id", sa.Integer(), nullable=True, index=True),
        sa.Column("uploaded_task_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("mime", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sha256", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("storage_key", sa.String(length=512), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="ready",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_agent_task_attach_tenant_user",
        "agent_task_attachments",
        ["tenant_id", "user_id", "created_at"],
    )
    op.create_index(
        "ix_agent_task_attach_thread",
        "agent_task_attachments",
        ["thread_id", "created_at"],
    )
    op.create_index(
        "ix_agent_task_attach_task",
        "agent_task_attachments",
        ["uploaded_task_id"],
    )
    op.create_index(
        "ix_agent_task_attach_sha",
        "agent_task_attachments",
        ["tenant_id", "sha256"],
    )

    op.create_table(
        "agent_task_attachment_links",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("attachment_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "task_id",
            "attachment_id",
            name="uq_agent_task_attachment_link",
        ),
    )
    op.create_index(
        "ix_agent_task_attachment_link_task",
        "agent_task_attachment_links",
        ["task_id"],
    )
    op.create_index(
        "ix_agent_task_attachment_link_attachment",
        "agent_task_attachment_links",
        ["attachment_id"],
    )


def downgrade() -> None:
    op.drop_table("agent_task_attachment_links")
    op.drop_table("agent_task_attachments")
