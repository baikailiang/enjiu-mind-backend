"""create knowledge_bases table
Revision ID: 0002_create_knowledge_bases
Revises: 0001_init_users
Create Date: 2026-08-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_create_knowledge_bases"
down_revision: Union[str, None] = "0001_init_users"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "knowledge_bases",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("name", sa.String(length=128), nullable=False, comment="知识库名称"),
        sa.Column('description', sa.Text(), nullable=True, comment='描述'),
        sa.Column("scene", sa.String(length=32), nullable=False, server_default="general", comment="场景标签"),
        sa.Column("doc_count", sa.Integer(), nullable=False, server_default="0", comment="文档数量"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        comment="知识库",
    )
    op.create_index("ix_knowledge_bases_name", "knowledge_bases", ["name"])


def downgrade() -> None:
    op.drop_index("ix_knowledge_bases_name", table_name="knowledge_bases")
    op.drop_table("knowledge_bases")
