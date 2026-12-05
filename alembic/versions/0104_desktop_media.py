"""Temporary desktop media jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0104_desktop_media"
down_revision = "0103_library_teams"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "desktop_media_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("suffix", sa.String(8), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("source_key", sa.String(255)),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("progress", sa.Integer(), nullable=False),
        sa.Column("message", sa.String(255), nullable=False),
        sa.Column("result", sa.JSON()),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_desktop_media_cache", "desktop_media_jobs", ["tenant_id", "user_id", "sha256", "suffix"])
    op.create_index("ix_desktop_media_expiry", "desktop_media_jobs", ["expires_at"])


def downgrade():
    op.drop_table("desktop_media_jobs")
