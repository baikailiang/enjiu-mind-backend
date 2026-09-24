"""知识库成员角色表（租户内编辑者 / 只读分层）

Revision ID: 0022_kb_members
Revises: 0021_multi_tenant_permissions
Create Date: 2026-09-21

只新增表，不改既有表：owner（kb.owner_id）与 superuser 的既有权限不变，
kb_members 是在其上叠加的授权层（editor 可上传/编辑，viewer 只读问答）。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0022_kb_members"
down_revision: Union[str, None] = "0021_multi_tenant_permissions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(table: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return table in inspector.get_table_names()


def upgrade() -> None:
    if _has_table("kb_members"):
        return
    op.create_table(
        "kb_members",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("kb_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False, server_default="viewer"),
        sa.UniqueConstraint("kb_id", "user_id", name="uq_kb_member"),
    )
    op.create_index("ix_kb_members_kb", "kb_members", ["kb_id"])
    op.create_index("ix_kb_members_user", "kb_members", ["user_id"])


def downgrade() -> None:
    if _has_table("kb_members"):
        op.drop_table("kb_members")
