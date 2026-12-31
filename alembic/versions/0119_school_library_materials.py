"""Add school organization library materials and org archive timestamp."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from app.models.school_library import SchoolLibraryMaterial

revision = "0119_school_library_materials"
down_revision = "0118_school_market_bundled_skills"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "org_units",
        sa.Column("archived_at", sa.DateTime(), nullable=True, comment="归档时间（删除组织时写入，资料保留）"),
    )
    SchoolLibraryMaterial.__table__.create(op.get_bind())


def downgrade():
    op.drop_table("school_library_materials")
    op.drop_column("org_units", "archived_at")
