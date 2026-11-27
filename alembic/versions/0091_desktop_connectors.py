"""Desktop OAuth connectors."""
from alembic import op
import sqlalchemy as sa

revision = "0091_desktop_connectors"
down_revision = "0090_memory_privacy"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "desktop_connector_bindings",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("account", sa.String(128), nullable=False),
        sa.Column("credential", sa.Text()),
        sa.Column("attempt_id", sa.String(36)),
        sa.Column("last_activity", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("tenant_id", "user_id", "provider", name="uq_dc_owner"),
    )
    op.create_table(
        "desktop_connector_attempts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("state_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("verifier", sa.Text()),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_desktop_connector_attempts_tenant_id", "desktop_connector_attempts", ["tenant_id"])
    op.create_index("ix_desktop_connector_attempts_expires_at", "desktop_connector_attempts", ["expires_at"])


def downgrade():
    op.drop_table("desktop_connector_attempts")
    op.drop_table("desktop_connector_bindings")