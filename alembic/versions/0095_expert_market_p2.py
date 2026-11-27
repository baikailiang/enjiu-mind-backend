"""Expert market P2: share codes and curated recommendations."""

from alembic import op
import sqlalchemy as sa

revision = "0095_expert_market_p2"
down_revision = "0094_expert_market"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "expert_share_codes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("uses", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("code", name="uq_expert_share_codes_code"),
    )
    op.create_index("ix_expert_share_codes_code", "expert_share_codes", ["code"])
    op.create_index("ix_expert_share_codes_item_id", "expert_share_codes", ["item_id"])

    op.create_table(
        "expert_market_recommendations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("scenario", sa.String(40), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("note", sa.String(200), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("item_id", name="uq_expert_market_recommendation_item"),
    )
    op.create_index(
        "ix_expert_market_recommendations_item_id",
        "expert_market_recommendations",
        ["item_id"],
    )


def downgrade():
    op.drop_table("expert_market_recommendations")
    op.drop_table("expert_share_codes")