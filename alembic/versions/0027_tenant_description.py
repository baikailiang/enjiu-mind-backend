"""tenants 表加 description 备注

Revision ID: 0027_tenant_description
Revises: 0026_permission_audit
Create Date: 2026-09-30

平台运营在组织总览里给每个组织一句用途 / 归属说明（如「继续教育学院 ·
2026 级试点」）。存量组织回填空串，不影响任何既有读取。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0027_tenant_description"
down_revision: Union[str, None] = "0026_permission_audit"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("description", sa.String(512), nullable=False,
                  server_default="", comment="备注"),
    )


def downgrade() -> None:
    op.drop_column("tenants", "description")
