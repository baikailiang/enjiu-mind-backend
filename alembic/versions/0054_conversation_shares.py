"""对话分享只读链接。

Revision ID: 0054_conversation_shares
Revises: 0053_app_display_ext
Create Date: 2026-10-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0054_conversation_shares"
down_revision: str = "0053_app_display_ext"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "wf_app_conversation_shares" in inspector.get_table_names():
        return
    op.create_table(
        "wf_app_conversation_shares",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户 ID"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="应用 ID"),
        sa.Column("conversation_id", sa.Integer(), nullable=False, comment="会话 ID"),
        sa.Column("token_hash", sa.String(length=64), nullable=False, comment="分享令牌 SHA-256"),
        sa.Column(
            "token_prefix", sa.String(length=12), nullable=False,
            server_default="", comment="分享令牌前缀（展示用）",
        ),
        sa.Column(
            "created_by", sa.Integer(), nullable=False,
            server_default="0", comment="创建人（公开分享为 0）",
        ),
        sa.Column(
            "revoked", sa.Boolean(), nullable=False,
            server_default="0", comment="是否已撤销",
        ),
        sa.Column("expires_at", sa.DateTime(), nullable=True, comment="过期时间；为空表示不过期"),
        sa.Column(
            "created_at", sa.DateTime(), server_default=sa.func.now(),
            nullable=False, comment="创建时间",
        ),
        sa.UniqueConstraint(
            "token_hash", name="uq_wf_app_conversation_share_token"
        ),
    )
    op.create_index(
        "ix_wf_app_conversation_shares_app",
        "wf_app_conversation_shares",
        ["tenant_id", "app_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_wf_app_conversation_shares_app", table_name="wf_app_conversation_shares"
    )
    op.drop_table("wf_app_conversation_shares")
