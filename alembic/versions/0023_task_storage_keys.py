"""knowledge_import_tasks: 原文档存储适配器标签列

Revision ID: 0023_task_storage_keys
Revises: 0022_kb_members
Create Date: 2026-09-22

storage_key / storage_driver 均可空：空 = 存量旧数据，读取侧回落
source_path 绝对路径（零破坏兼容）。新写入的任务由存储适配器打标。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0023_task_storage_keys"
down_revision: Union[str, None] = "0022_kb_members"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "knowledge_import_tasks"


def _has_column(column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return column in {item["name"] for item in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    if not _has_column("storage_key"):
        op.add_column(
            _TABLE,
            sa.Column("storage_key", sa.String(512), nullable=True,
                      comment="存储对象键；空表示存量本地路径数据"),
        )
    if not _has_column("storage_driver"):
        op.add_column(
            _TABLE,
            sa.Column("storage_driver", sa.String(16), nullable=True,
                      comment="写入时的存储驱动：local/minio"),
        )


def downgrade() -> None:
    # 权限列保留不删（降级侧旧代码不读不写即可）
    pass
