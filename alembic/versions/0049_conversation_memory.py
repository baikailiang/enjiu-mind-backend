"""工作流应用的会话记忆。

Revision ID: 0049_conversation_memory
Revises: 0048_feishu_channels
Create Date: 2026-10-24
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0049_conversation_memory"
down_revision: str = "0048_feishu_channels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_workflow_runs",
        sa.Column(
            "conversation_id",
            sa.Integer(),
            nullable=True,
            comment="会话记忆 ID；未开启记忆时为空",
        ),
    )
    op.create_index(
        "ix_wf_workflow_runs_conversation_id",
        "wf_workflow_runs",
        ["conversation_id"],
    )

    op.create_table(
        "wf_app_conversations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column("workflow_id", sa.Integer(), nullable=False, comment="来源工作流 ID"),
        sa.Column(
            "channel",
            sa.String(length=16),
            nullable=False,
            comment="入口渠道 app/public/dingtalk/feishu",
        ),
        sa.Column(
            "external_key",
            sa.String(length=64),
            nullable=False,
            comment="外部会话键 SHA-256",
        ),
        sa.Column(
            "user_id",
            sa.Integer(),
            nullable=True,
            comment="应用内会话的登录用户；渠道/公开会话为空",
        ),
        sa.Column(
            "title",
            sa.String(length=200),
            nullable=False,
            server_default="",
            comment="会话标题（预留）",
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="active",
            comment="会话状态",
        ),
        sa.Column("last_message_at", sa.DateTime(), nullable=True, comment="最近一轮时间"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint(
            "tenant_id", "app_id", "channel", "external_key",
            name="uq_wf_app_conversation_key",
        ),
    )
    op.create_index(
        "ix_wf_app_conversations_app",
        "wf_app_conversations",
        ["tenant_id", "app_id", "updated_at"],
    )

    op.create_table(
        "wf_app_conversation_turns",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column("conversation_id", sa.Integer(), nullable=False, comment="会话 ID"),
        sa.Column("run_id", sa.Integer(), nullable=False, comment="工作流运行 ID"),
        sa.Column(
            "user_content",
            sa.Text(),
            nullable=False,
            comment="本轮用户内容",
        ),
        sa.Column(
            "assistant_content",
            sa.Text(),
            nullable=False,
            comment="本轮最终回答",
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="succeeded",
            comment="succeeded/failed/stopped",
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.UniqueConstraint(
            "conversation_id", "run_id",
            name="uq_wf_app_conversation_turn_run",
        ),
    )
    op.create_index(
        "ix_wf_app_conversation_turns_conversation",
        "wf_app_conversation_turns",
        ["conversation_id", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_wf_app_conversation_turns_conversation",
        table_name="wf_app_conversation_turns",
    )
    op.drop_table("wf_app_conversation_turns")
    op.drop_index("ix_wf_app_conversations_app", table_name="wf_app_conversations")
    op.drop_table("wf_app_conversations")
    op.drop_index("ix_wf_workflow_runs_conversation_id", table_name="wf_workflow_runs")
    op.drop_column("wf_workflow_runs", "conversation_id")
