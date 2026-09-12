"""add hash-based URL page de-duplication for existing databases

Revision ID: 0012_url_page_hash
Revises: 0011_import_task_url_source
"""
from typing import Sequence, Union
import hashlib

import sqlalchemy as sa
from alembic import op

revision: str = "0012_url_page_hash"
down_revision: Union[str, None] = "0011_import_task_url_source"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("knowledge_url_pages")}
    if "canonical_url_hash" not in columns:
        op.add_column(
            "knowledge_url_pages",
            sa.Column("canonical_url_hash", sa.String(length=64), nullable=True),
        )
        bind.execute(
            sa.text(
                "UPDATE knowledge_url_pages "
                "SET canonical_url_hash = :hash "
                "WHERE canonical_url_hash IS NULL"
            ),
            {"hash": ""},
        )
        rows = bind.execute(
            sa.text("SELECT id, canonical_url FROM knowledge_url_pages WHERE canonical_url_hash = ''")
        ).all()

        for row in rows:
            bind.execute(
                sa.text(
                    "UPDATE knowledge_url_pages SET canonical_url_hash = :hash WHERE id = :id"
                ),
                {"id": row.id, "hash": hashlib.sha256(row.canonical_url.encode("utf-8")).hexdigest()},
            )
        op.alter_column(
            "knowledge_url_pages",
            "canonical_url_hash",
            existing_type=sa.String(length=64),
            nullable=False,
        )

    constraints = inspector.get_unique_constraints("knowledge_url_pages")
    old_constraint = next(
        (item["name"] for item in constraints if item["name"] == "uq_url_page_source_url"),
        None,
    )
    if old_constraint:
        op.drop_constraint(old_constraint, "knowledge_url_pages", type_="unique")
    refreshed = sa.inspect(bind).get_unique_constraints("knowledge_url_pages")
    if not any(
        item["name"] == "uq_url_page_source_url"
        and item.get("column_names") == ["source_id", "canonical_url_hash"]
        for item in refreshed
    ):
        op.create_unique_constraint(
            "uq_url_page_source_url",
            "knowledge_url_pages",
            ["source_id", "canonical_url_hash"],
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    constraints = inspector.get_unique_constraints("knowledge_url_pages")
    if any(item["name"] == "uq_url_page_source_url" for item in constraints):
        op.drop_constraint("uq_url_page_source_url", "knowledge_url_pages", type="unique")
    columns = {column["name"] for column in inspector.get_columns("knowledge_url_pages")}
    if "canonical_url_hash" in columns:
        op.drop_column("knowledge_url_pages", "canonical_url_hash")
    refreshed = sa.inspect(op.get_bind()).get_unique_constraints("knowledge_url_pages")
    if not any(
        item["name"] == "uq_url_page_source_url"
        and item.get("column_names") == ["source_id", "canonical_url"]
        for item in refreshed
    ):
        op.create_unique_constraint(
            "uq_url_page_source_url",
            "knowledge_url_pages",
            ["source_id", "canonical_url"],
        )
