"""create persisted URL crawl sources and pages

Revision ID: 0010_url_sources
Revises: 0009_import_task_progress
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010_url_sources"
down_revision: Union[str, None] = "0009_import_task_progress"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "knowledge_url_sources",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("kb_id", sa.Integer(), nullable=False),
        sa.Column("root_url", sa.String(length=2048), nullable=False),
        sa.Column("batch_id", sa.String(length=32), nullable=True),
        sa.Column("config", sa.Text(), nullable=False),
        sa.Column("sync_frequency", sa.String(length=16), nullable=False, server_default="manual"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_sync_at", sa.DateTime(), nullable=True),
        sa.Column("next_sync_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_knowledge_url_sources_kb_id", "knowledge_url_sources", ["kb_id"])
    op.create_index("ix_knowledge_url_sources_next_sync_at", "knowledge_url_sources", ["next_sync_at"])

    op.create_table(
        "knowledge_url_pages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("canonical_url", sa.String(length=2048), nullable=False),
        sa.Column("canonical_url_hash", sa.String(length=64), nullable=False),
        sa.Column("depth", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("title", sa.String(length=512), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("etag", sa.String(length=512), nullable=True),
        sa.Column("last_modified", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("task_id", sa.String(length=32), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("source_id", "canonical_url_hash", name="uq_url_page_source_url"),
    )
    op.create_index("ix_knowledge_url_pages_source_id", "knowledge_url_pages", ["source_id"])
    op.create_index("ix_knowledge_url_pages_task_id", "knowledge_url_pages", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_knowledge_url_pages_task_id", table_name="knowledge_url_pages")
    op.drop_index("ix_knowledge_url_pages_source_id", table_name="knowledge_url_pages")
    op.drop_table("knowledge_url_pages")
    op.drop_index("ix_knowledge_url_sources_next_sync_at", table_name="knowledge_url_sources")
    op.drop_index("ix_knowledge_url_sources_kb_id", table_name="knowledge_url_sources")
    op.drop_table("knowledge_url_sources")
