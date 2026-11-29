"""Generic connector market + OAuth broker.

独立于 desktop_connectors（GitHub 专用表）。连接器包存对象存储，本迁移
只建目录、版本、安装遥测、OAuth 绑定与一次性授权事务表。
"""

from alembic import op
import sqlalchemy as sa

revision = "0097_connector_market"
down_revision = "0096_skill_market"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "connector_market_items",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=True),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("display_name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.String(40), nullable=False),
        sa.Column("tags_json", sa.Text(), nullable=False),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("latest_version", sa.String(32), nullable=False),
        sa.Column("install_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("publisher_name", sa.String(80), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "slug", name="uq_connector_market_item_tenant_slug"),
    )
    op.create_index("ix_connector_market_items_tenant_id", "connector_market_items", ["tenant_id"])
    op.create_index("ix_connector_market_items_slug", "connector_market_items", ["slug"])
    op.create_index("ix_connector_market_items_status", "connector_market_items", ["status"])

    op.create_table(
        "connector_market_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("semver", sa.String(32), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("mcp_url", sa.String(2048), nullable=False),
        sa.Column("auth_json", sa.Text(), nullable=False),
        sa.Column("changelog", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("item_id", "semver", name="uq_connector_market_version_semver"),
    )
    op.create_index("ix_connector_market_versions_item_id", "connector_market_versions", ["item_id"])
    op.create_index(
        "ix_connector_market_versions_fingerprint", "connector_market_versions", ["fingerprint"]
    )
    op.create_index("ix_connector_market_versions_status", "connector_market_versions", ["status"])

    op.create_table(
        "connector_market_installs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("device_id", sa.String(64), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("installed_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "tenant_id", "user_id", "device_id", "item_id",
            name="uq_connector_market_install_device",
        ),
    )
    op.create_index("ix_connector_market_installs_tenant_id", "connector_market_installs", ["tenant_id"])
    op.create_index("ix_connector_market_installs_user_id", "connector_market_installs", ["user_id"])
    op.create_index("ix_connector_market_installs_item_id", "connector_market_installs", ["item_id"])

    op.create_table(
        "connector_oauth_bindings",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("account", sa.String(128), nullable=False),
        sa.Column("access_token_enc", sa.Text(), nullable=True),
        sa.Column("refresh_token_enc", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("scopes_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "tenant_id", "user_id", "slug", name="uq_connector_oauth_binding_owner"
        ),
    )
    op.create_index("ix_connector_oauth_bindings_tenant_id", "connector_oauth_bindings", ["tenant_id"])
    op.create_index("ix_connector_oauth_bindings_user_id", "connector_oauth_bindings", ["user_id"])
    op.create_index("ix_connector_oauth_bindings_slug", "connector_oauth_bindings", ["slug"])

    op.create_table(
        "connector_oauth_attempts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("state_hash", sa.String(64), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(64), nullable=False),
        sa.Column("verifier_enc", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("access_token_enc", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(), nullable=True),
        sa.Column("account", sa.String(128), nullable=False),
        sa.Column("scopes_json", sa.Text(), nullable=False),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=False),
        sa.UniqueConstraint("state_hash", name="uq_connector_oauth_attempt_state"),
    )
    op.create_index("ix_connector_oauth_attempts_tenant_id", "connector_oauth_attempts", ["tenant_id"])
    op.create_index("ix_connector_oauth_attempts_user_id", "connector_oauth_attempts", ["user_id"])
    op.create_index("ix_connector_oauth_attempts_slug", "connector_oauth_attempts", ["slug"])
    op.create_index("ix_connector_oauth_attempts_expires_at", "connector_oauth_attempts", ["expires_at"])


def downgrade():
    op.drop_table("connector_oauth_attempts")
    op.drop_table("connector_oauth_bindings")
    op.drop_table("connector_market_installs")
    op.drop_table("connector_market_versions")
    op.drop_table("connector_market_items")
