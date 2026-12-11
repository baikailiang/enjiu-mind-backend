"""删除「超级管理员」概念：users.is_superuser 列下线。

这个项目只有学校端：管理员就是本校的 owner/admin（tenant_role）。
初始账号由 init_db 创建并绑定为默认组织 owner。迁移只会删列，不动行。

Revision ID: 0109_drop_user_is_superuser
Revises: 0108_drop_workflow_tables
Create Date: 2026-12-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0109_drop_user_is_superuser"
down_revision: str = "0108_drop_workflow_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("users", "is_superuser")


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column("is_superuser", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )
