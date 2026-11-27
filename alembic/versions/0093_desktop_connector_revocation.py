"""Recoverable desktop connector revocation state."""
from alembic import op
import sqlalchemy as sa

revision = "0093_desktop_connector_revocation"
down_revision = "0092_desktop_plaza"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "desktop_connector_bindings",
        sa.Column("credential_version", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column(
        "desktop_connector_bindings",
        sa.Column("revoke_requested_at", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "desktop_connector_bindings",
        sa.Column("revoke_error", sa.Text(), nullable=True),
    )


def downgrade():
    op.drop_column("desktop_connector_bindings", "revoke_error")
    op.drop_column("desktop_connector_bindings", "revoke_requested_at")
    op.drop_column("desktop_connector_bindings", "credential_version")
