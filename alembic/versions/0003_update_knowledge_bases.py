"""update knowledge bases

Revision ID: 0003_update_knowledge_bases
Revises: 0002_create_knowledge_bases
Create Date: 2026-08-20

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_update_knowledge_bases"
down_revision: Union[str, None] = "0002_create_knowledge_bases"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 新增图标字段
    op.add_column(
        "knowledge_bases",
        sa.Column("icon", sa.String(length=255), nullable=True, comment="图标标识"),
    )

    # 新增软删除字段
    op.add_column(
        "knowledge_bases",
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default="0", comment="是否已删除"),
    )
    op.add_column(
        "knowledge_bases",
        sa.Column("deleted_at", sa.DateTime(), nullable=True, comment="删除时间"),
    )

    # 将 description 为 NULL 的旧数据更新为空字符串，避免设置非空约束失败
    op.execute("UPDATE knowledge_bases SET description = '' WHERE description IS NULL")

    # 将 description 改为非空（Text 类型在 MySQL 中不支持默认值，依赖 Python default 回填）
    op.alter_column(
        "knowledge_bases",
        "description",
        existing_type=sa.Text(),
        nullable=False,
        existing_comment="描述",
    )


def downgrade() -> None:
    # 回滚：恢复 description 可空
    op.alter_column(
        "knowledge_bases",
        "description",
        existing_type=sa.Text(),
        nullable=True,
        existing_comment="描述",
    )

    # 移除软删除和图标字段
    op.drop_column("knowledge_bases", "deleted_at")
    op.drop_column("knowledge_bases", "is_deleted")
    op.drop_column("knowledge_bases", "icon")
