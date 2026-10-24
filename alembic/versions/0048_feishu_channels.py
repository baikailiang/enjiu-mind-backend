"""飞书 Channel 机器人接入。

Revision ID: 0048_feishu_channels
Revises: 0047_dingtalk_media_inputs
Create Date: 2026-10-24
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0048_feishu_channels"
down_revision: str = "0047_dingtalk_media_inputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wf_app_feishu_channels",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column("feishu_app_id", sa.String(length=128), nullable=False, comment="飞书 App ID"),
        sa.Column(
            "feishu_app_secret_encrypted",
            sa.Text(),
            nullable=False,
            comment="飞书 App Secret 密文",
        ),
        sa.Column(
            "input_field",
            sa.String(length=64),
            nullable=False,
            server_default="",
            comment="接收飞书文本的工作流输入参数名",
        ),
        sa.Column(
            "image_field",
            sa.String(length=64),
            nullable=True,
            comment="接收飞书图片的工作流图片参数名",
        ),
        sa.Column(
            "document_field",
            sa.String(length=64),
            nullable=True,
            comment="接收飞书文件的工作流文档参数名",
        ),
        sa.Column(
            "reply_format",
            sa.String(length=16),
            nullable=False,
            server_default="text",
            comment="回复格式 text/markdown/card",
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
        sa.UniqueConstraint("app_id", name="uq_wf_feishu_channel_app"),
        sa.UniqueConstraint(
            "tenant_id", "feishu_app_id", name="uq_wf_feishu_channel_feishu_app"
        ),
    )
    op.create_index(
        "ix_wf_feishu_channels_tenant",
        "wf_app_feishu_channels",
        ["tenant_id", "is_enabled"],
    )

    op.create_table(
        "wf_feishu_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("channel_id", sa.Integer(), nullable=False, comment="渠道配置 ID"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column("message_id", sa.String(length=128), nullable=False, comment="飞书消息 ID"),
        sa.Column("chat_id", sa.String(length=128), nullable=True, comment="飞书会话 ID"),
        sa.Column("chat_type", sa.String(length=32), nullable=True, comment="飞书会话类型"),
        sa.Column("sender_id", sa.String(length=128), nullable=True, comment="发送人 ID"),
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
        sa.UniqueConstraint("channel_id", "message_id", name="uq_wf_feishu_message"),
    )
    op.create_index(
        "ix_wf_feishu_messages_channel",
        "wf_feishu_messages",
        ["channel_id", "created_at"],
    )
    op.create_index(
        "ix_wf_feishu_messages_app",
        "wf_feishu_messages",
        ["app_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_wf_feishu_messages_app", table_name="wf_feishu_messages")
    op.drop_index("ix_wf_feishu_messages_channel", table_name="wf_feishu_messages")
    op.drop_table("wf_feishu_messages")
    op.drop_index("ix_wf_feishu_channels_tenant", table_name="wf_app_feishu_channels")
    op.drop_table("wf_app_feishu_channels")
