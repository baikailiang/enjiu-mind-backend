"""Drop unused material processing status columns from school library table."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0121_school_library_drop_processing_status"
down_revision = "0120_school_market_enterprise_pool"
branch_labels = None
depends_on = None

_TABLE = "school_library_materials"


def _columns() -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade():
    # 0119 用当前模型建表，新库里这两列本来就不存在；
    # 旧库（模型还没删列时建的）才有。所以按“存在才删”处理，保证两种库都能升级。
    existing = _columns()
    if "error_message" in existing:
        op.drop_column(_TABLE, "error_message")
    if "status" in existing:
        op.drop_column(_TABLE, "status")


def downgrade():
    existing = _columns()
    if "status" not in existing:
        op.add_column(
            _TABLE,
            sa.Column("status", sa.String(16), nullable=False, server_default="processed", comment="处理状态"),
        )
    if "error_message" not in existing:
        op.add_column(
            _TABLE,
            sa.Column("error_message", sa.String(500), nullable=False, server_default="", comment="处理失败原因"),
        )
