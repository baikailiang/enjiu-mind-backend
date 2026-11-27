"""Metadata and author follows for the desktop knowledge plaza."""
from alembic import op
import sqlalchemy as sa

revision = "0092_desktop_plaza"
down_revision = "0091_desktop_connectors"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("knowledge_plaza_entries", sa.Column("desktop_kind", sa.String(16)))
    op.add_column("knowledge_plaza_entries", sa.Column("desktop_course", sa.String(128)))
    op.add_column("knowledge_plaza_entries", sa.Column("desktop_about", sa.Text()))
    op.add_column("knowledge_plaza_entries", sa.Column("desktop_quote_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("knowledge_plaza_entries", sa.Column("publication_revision", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "knowledge_plaza_author_follows",
        sa.Column("tenant_id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), primary_key=True),
        sa.Column("author_id", sa.Integer(), primary_key=True),
    )
    op.create_index("ix_plaza_author_followers", "knowledge_plaza_author_follows", ["tenant_id", "author_id"])


def downgrade():
    op.drop_table("knowledge_plaza_author_follows")
    for name in ("publication_revision", "desktop_quote_count", "desktop_about", "desktop_course", "desktop_kind"):
        op.drop_column("knowledge_plaza_entries", name)
