"""permission_audit 表：权限变更审计

Revision ID: 0026_permission_audit
Revises: 0025_grants
Create Date: 2026-09-29

所有权限变更留痕：谁、什么时候、给谁、做了什么。

`detail` 用 Text 存 JSON 文本而不是 SQLAlchemy 的 JSON 类型 ——
JSON 类型在 MySQL 上的行为随版本变（5.7 / 8.0 差异），Text 跨库更稳，
读取侧自己 json.loads 即可。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0026_permission_audit"
down_revision: Union[str, None] = "0025_grants"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "permission_audit",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("target", sa.String(255), nullable=False, server_default=""),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_permission_audit_tenant_id", "permission_audit", ["tenant_id"])
    op.create_index("ix_permission_audit_actor_id", "permission_audit", ["actor_id"])
    op.create_index("ix_permission_audit_action", "permission_audit", ["action"])
    op.create_index("ix_permission_audit_created_at", "permission_audit", ["created_at"])


def downgrade() -> None:
    for idx in ("ix_permission_audit_created_at", "ix_permission_audit_action",
                "ix_permission_audit_actor_id", "ix_permission_audit_tenant_id"):
        op.drop_index(idx, table_name="permission_audit")
    op.drop_table("permission_audit")
