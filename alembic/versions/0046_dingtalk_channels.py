"""钉钉 Stream 机器人接入。

Revision ID: 0046_dingtalk_channels
Revises: 0045_app_token_plain
Create Date: 2026-10-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0046_dingtalk_channels"
down_revision: str = "0045_app_token_plain"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wf_app_dingtalk_channels",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column("client_id", sa.String(length=128), nullable=False, comment="钉钉 Client ID / AppKey"),
        sa.Column("client_secret_encrypted", sa.Text(), nullable=False, comment="Client Secret 密文"),
        sa.Column("input_field", sa.String(length=64), nullable=False, comment="接收钉钉文本的输入参数名"),
        sa.Column(
            "reply_format",
            sa.String(length=16),
            nullable=False,
            server_default="text",
            comment="回复格式 text/markdown",
        ),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default="1", comment="是否启用"),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="pending",
            comment="通道进程状态",
        ),
        sa.Column("last_error", sa.Text(), nullable=True, comment="最近一次错误"),
        sa.Column("last_connected_at", sa.DateTime(), nullable=True, comment="最近一次连接时间"),
        sa.Column("last_message_at", sa.DateTime(), nullable=True, comment="最近一次收到消息时间"),
        sa.Column("worker_heartbeat_at", sa.DateTime(), nullable=True, comment="通道进程心跳（UTC）"),
        sa.Column("created_by", sa.Integer(), nullable=False, comment="创建人"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("app_id", name="uq_wf_dingtalk_channel_app"),
        sa.UniqueConstraint("tenant_id", "client_id", name="uq_wf_dingtalk_channel_client"),
    )
    op.create_index(
        "ix_wf_dingtalk_channels_tenant",
        "wf_app_dingtalk_channels",
        ["tenant_id", "is_enabled"],
    )

    op.create_table(
        "wf_dingtalk_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("channel_id", sa.Integer(), nullable=False, comment="渠道配置 ID"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column("message_id", sa.String(length=128), nullable=False, comment="钉钉消息 ID"),
        sa.Column("conversation_id", sa.String(length=128), nullable=True, comment="钉钉会话 ID"),
        sa.Column("conversation_type", sa.String(length=32), nullable=True, comment="钉钉会话类型"),
        sa.Column("sender_id", sa.String(length=128), nullable=True, comment="发送人 ID"),
        sa.Column("sender_staff_id", sa.String(length=128), nullable=True, comment="发送人 Staff ID"),
        sa.Column("sender_nick", sa.String(length=128), nullable=True, comment="发送人昵称"),
        sa.Column("content", sa.Text(), nullable=False, comment="收到的文本"),
        sa.Column("run_id", sa.Integer(), nullable=True, comment="工作流运行 ID"),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default="received",
            comment="received/running/replied/failed/ignored",
        ),
        sa.Column("reply_text", sa.Text(), nullable=True, comment="实际回复内容"),
        sa.Column("error_message", sa.Text(), nullable=True, comment="失败原因"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("channel_id", "message_id", name="uq_wf_dingtalk_message"),
    )
    op.create_index(
        "ix_wf_dingtalk_messages_channel",
        "wf_dingtalk_messages",
        ["channel_id", "created_at"],
    )
    op.create_index(
        "ix_wf_dingtalk_messages_app",
        "wf_dingtalk_messages",
        ["app_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_wf_dingtalk_messages_app", table_name="wf_dingtalk_messages")
    op.drop_index("ix_wf_dingtalk_messages_channel", table_name="wf_dingtalk_messages")
    op.drop_table("wf_dingtalk_messages")
    op.drop_index("ix_wf_dingtalk_channels_tenant", table_name="wf_app_dingtalk_channels")
    op.drop_table("wf_app_dingtalk_channels")
