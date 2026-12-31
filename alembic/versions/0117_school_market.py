"""Link school market drafts, releases and audience roles."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import MEDIUMTEXT

from app.models.school_market import SchoolMarketDraft, SchoolMarketRelease, SchoolMarketRole

revision = "0117_school_market"
down_revision = "0116_desktop_sessions"
branch_labels = None
depends_on = None


def upgrade():
    SchoolMarketDraft.__table__.create(op.get_bind())
    SchoolMarketRole.__table__.create(op.get_bind())
    SchoolMarketRelease.__table__.create(op.get_bind())
    if op.get_bind().dialect.name in {"mysql", "mariadb"}:
        op.alter_column("expert_market_versions", "agent_md",
                        existing_type=sa.Text(), type_=MEDIUMTEXT(), existing_nullable=False)


def downgrade():
    if op.get_bind().dialect.name in {"mysql", "mariadb"}:
        op.alter_column("expert_market_versions", "agent_md",
                        existing_type=MEDIUMTEXT(), type_=sa.Text(), existing_nullable=False)
    op.drop_table("school_market_releases")
    op.drop_table("school_market_roles")
    op.drop_table("school_market_drafts")
