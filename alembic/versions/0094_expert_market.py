"""Expert market: independent catalog, versions, entitlements and installs.

与技能包 / 知识广场 / 智能体定义完全独立；文件存对象存储，表中只放索引。
"""

from alembic import op
import sqlalchemy as sa

revision = "0094_expert_market"
down_revision = "0093_desktop_connector_revocation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "expert_market_items",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=True),
        sa.Column("bundle", sa.String(64), nullable=False),
        sa.Column("display_name", sa.String(60), nullable=False),
        sa.Column("profession", sa.String(40), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.String(40), nullable=False),
        sa.Column("tags_json", sa.Text(), nullable=False),
        sa.Column("resource_id", sa.String(64), nullable=False),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("access_policy_json", sa.Text(), nullable=False),
        sa.Column("latest_version_id", sa.Integer(), nullable=True),
        sa.Column("install_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("favorite_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("publisher_id", sa.Integer(), nullable=True),
        sa.Column("publisher_name", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "bundle", name="uq_expert_market_item_tenant_bundle"),
    )
    op.create_index("ix_expert_market_items_tenant_id", "expert_market_items", ["tenant_id"])
    op.create_index("ix_expert_market_items_bundle", "expert_market_items", ["bundle"])
    op.create_index("ix_expert_market_items_status", "expert_market_items", ["status"])

    op.create_table(
        "expert_market_versions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("semver", sa.String(32), nullable=False),
        sa.Column("storage_key", sa.String(500), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prompt_chars", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("plugin_json", sa.Text(), nullable=False),
        sa.Column("agent_md", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("changelog", sa.Text(), nullable=False),
        sa.Column("review_note", sa.Text(), nullable=False),
        sa.Column("published_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("item_id", "semver", name="uq_expert_market_version_semver"),
    )
    op.create_index("ix_expert_market_versions_item_id", "expert_market_versions", ["item_id"])
    op.create_index("ix_expert_market_versions_fingerprint", "expert_market_versions", ["fingerprint"])
    op.create_index("ix_expert_market_versions_status", "expert_market_versions", ["status"])

    op.create_table(
        "expert_market_entitlements",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("granted_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_expert_market_entitlements_tenant_id", "expert_market_entitlements", ["tenant_id"])
    op.create_index("ix_expert_market_entitlements_item_id", "expert_market_entitlements", ["item_id"])

    op.create_table(
        "expert_market_installs",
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
            name="uq_expert_market_install_device",
        ),
    )
    op.create_index("ix_expert_market_installs_tenant_id", "expert_market_installs", ["tenant_id"])
    op.create_index("ix_expert_market_installs_user_id", "expert_market_installs", ["user_id"])
    op.create_index("ix_expert_market_installs_item_id", "expert_market_installs", ["item_id"])


def downgrade():
    op.drop_table("expert_market_installs")
    op.drop_table("expert_market_entitlements")
    op.drop_table("expert_market_versions")
    op.drop_table("expert_market_items")