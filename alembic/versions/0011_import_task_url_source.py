"""add URL source reference to import tasks

Revision ID: 0011_import_task_url_source
Revises: 0010_url_sources
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0011_import_task_url_source"
down_revision: Union[str, None] = "0010_url_sources"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "knowledge_import_tasks",
        sa.Column("url_source_id", sa.Integer(), nullable=True, comment="关联的 URL 来源 ID"),
    )
    op.create_index("ix_knowledge_import_tasks_url_source_id", "knowledge_import_tasks", ["url_source_id"])


def downgrade() -> None:
    op.drop_index("ix_knowledge_import_tasks_url_source_id", table_name="knowledge_import_tasks")
    op.drop_column("knowledge_import_tasks", "url_source_id")
