"""Browser approval and revocable desktop sessions."""

import sqlalchemy as sa
from alembic import op

revision = "0116_desktop_sessions"
down_revision = "0115_school_skill_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "desktop_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code_digest", sa.String(64), nullable=True),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
    )
    op.create_index("ix_desktop_sessions_expires_at", "desktop_sessions", ["expires_at"])


def downgrade() -> None:
    op.drop_table("desktop_sessions")
