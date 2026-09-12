"""add batch id to persisted URL sources

Revision ID: 0013_url_source_batch
Revises: 0012_url_page_hash
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0013_url_source_batch"
down_revision: Union[str, None] = "0012_url_page_hash"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("knowledge_url_sources")}
    if "batch_id" not in columns:
        op.add_column(
            "knowledge_url_sources",
            sa.Column("batch_id", sa.String(length=32), nullable=True),
        )
        op.create_index(
            "ix_knowledge_url_sources_batch_id",
            "knowledge_url_sources",
            ["batch_id"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    indexes = {index["name"] for index in inspector.get_indexes("knowledge_url_sources")}
    if "ix_knowledge_url_sources_batch_id" in indexes:
        op.drop_index(
            "ix_knowledge_url_sources_batch_id",
            table_name="knowledge_url_sources",
        )
    columns = {column["name"] for column in inspector.get_columns("knowledge_url_sources")}
    if "batch_id" in columns:
        op.drop_column("knowledge_url_sources", "batch_id")
