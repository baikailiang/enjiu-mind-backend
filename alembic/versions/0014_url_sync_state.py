"""extend URL synchronization state and expose source URLs on tasks"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0014_url_sync_state"
down_revision: Union[str, None] = "0013_url_source_batch"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _add_column(table: str, column: sa.Column) -> None:
    inspector = sa.inspect(op.get_bind())
    names = {item["name"] for item in inspector.get_columns(table)}
    if column.name not in names:
        op.add_column(table, column)


def _add_index(name: str, table: str, columns: list[str]) -> None:
    inspector = sa.inspect(op.get_bind())
    names = {item["name"] for item in inspector.get_indexes(table)}
    if name not in names:
        op.create_index(name, table, columns)


def upgrade() -> None:
    _add_column("knowledge_url_sources", sa.Column("active_batch_id", sa.String(32), nullable=True))
    _add_column("knowledge_url_sources", sa.Column("last_batch_id", sa.String(32), nullable=True))
    _add_column("knowledge_url_sources", sa.Column("sync_status", sa.String(16), nullable=False, server_default="idle"))
    _add_column("knowledge_url_sources", sa.Column("last_sync_status", sa.String(16), nullable=True))
    _add_column("knowledge_url_sources", sa.Column("last_sync_pages", sa.Integer(), nullable=False, server_default="0"))
    _add_column("knowledge_url_sources", sa.Column("last_sync_imported", sa.Integer(), nullable=False, server_default="0"))
    _add_column("knowledge_url_sources", sa.Column("last_sync_failed", sa.Integer(), nullable=False, server_default="0"))
    for name, column in (
        ("ix_knowledge_url_sources_active_batch_id", "active_batch_id"),
        ("ix_knowledge_url_sources_last_batch_id", "last_batch_id"),
    ):
        _add_index(name, "knowledge_url_sources", [column])

    _add_column("knowledge_url_pages", sa.Column("previous_task_id", sa.String(32), nullable=True))
    _add_column("knowledge_url_pages", sa.Column("original_url", sa.String(2048), nullable=True))
    _add_column("knowledge_url_pages", sa.Column("last_seen_batch_id", sa.String(32), nullable=True))
    _add_index("ix_knowledge_url_pages_previous_task_id", "knowledge_url_pages", ["previous_task_id"])
    _add_index("ix_knowledge_url_pages_last_seen_batch_id", "knowledge_url_pages", ["last_seen_batch_id"])

    _add_column("knowledge_import_tasks", sa.Column("source_url", sa.String(2048), nullable=True))
    _add_column("knowledge_import_tasks", sa.Column("canonical_url", sa.String(2048), nullable=True))
    _add_column("knowledge_import_tasks", sa.Column("parent_task_id", sa.String(32), nullable=True))
    _add_column("knowledge_import_tasks", sa.Column("task_type", sa.String(32), nullable=False, server_default="document"))
    _add_index("ix_knowledge_import_tasks_parent_task_id", "knowledge_import_tasks", ["parent_task_id"])


def downgrade() -> None:
    # Downgrade is intentionally conservative for mixed-version deployments.
    pass
