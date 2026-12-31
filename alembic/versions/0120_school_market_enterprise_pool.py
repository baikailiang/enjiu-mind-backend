"""Add enterprise pool upload state and pool source fields on market items."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from app.models.school_market import SchoolMarketEnterpriseUpload

revision = "0120_school_market_enterprise_pool"
down_revision = "0119_school_library_materials"
branch_labels = None
depends_on = None

ITEM_TABLES = ("expert_market_items", "skill_market_items", "connector_market_items")


def upgrade():
    SchoolMarketEnterpriseUpload.__table__.create(op.get_bind())
    for table in ITEM_TABLES:
        op.add_column(
            table,
            sa.Column("origin_kind", sa.String(16), nullable=False, server_default="local"),
        )
        op.add_column(
            table,
            sa.Column("source_school_code", sa.String(64), nullable=False, server_default=""),
        )
        op.add_column(
            table,
            sa.Column("source_school_name", sa.String(128), nullable=False, server_default=""),
        )
        op.add_column(
            table,
            sa.Column("origin_slug", sa.String(64), nullable=False, server_default=""),
        )


def downgrade():
    for table in ITEM_TABLES:
        op.drop_column(table, "origin_slug")
        op.drop_column(table, "source_school_name")
        op.drop_column(table, "source_school_code")
        op.drop_column(table, "origin_kind")
    op.drop_table("school_market_enterprise_uploads")
