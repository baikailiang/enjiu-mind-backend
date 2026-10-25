"""通用渠道接入基座（wf_app_channels / wf_app_channel_messages）。

钉钉、飞书沿用各自的表；本迁移只为后续平台（企业微信、公众号、微信客服、
QQ 等）提供统一的渠道配置与消息幂等表。

Revision ID: 0050_app_channels
Revises: 0049_conversation_memory
Create Date: 2026-10-25
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0050_app_channels"
down_revision: str = "0049_conversation_memory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wf_app_channels",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column("channel_type", sa.String(length=32), nullable=False, comment="渠道类型（适配器标识）"),
        sa.Column("display_name", sa.String(length=64), nullable=False, comment="渠道显示名，同一应用内唯一"),
        sa.Column("config_encrypted", sa.Text(), nullable=False, comment="渠道配置 JSON 密文"),
        sa.Column(
            "config_fingerprint",
            sa.String(length=64),
            nullable=False,
            server_default="",
            comment="配置指纹",
        ),
        sa.Column(
            "input_field",
            sa.String(length=64),
            nullable=False,
            server_default="",
            comment="接收文本的工作流输入参数名",
        ),
        sa.Column("image_field", sa.String(length=64), nullable=True, comment="接收图片的工作流图片参数名"),
        sa.Column("document_field", sa.String(length=64), nullable=True, comment="接收文件的工作流文档参数名"),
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
            comment="pending/connecting/connected/error/disabled",
        ),
        sa.Column("last_error", sa.Text(), nullable=True, comment="最近一次错误"),
        sa.Column("last_connected_at", sa.DateTime(), nullable=True, comment="最近一次连接成功时间"),
        sa.Column("last_message_at", sa.DateTime(), nullable=True, comment="最近一条消息时间"),
        sa.Column("worker_heartbeat_at", sa.DateTime(), nullable=True, comment="连接型渠道的 worker 心跳"),
        sa.Column("created_by", sa.Integer(), nullable=False, comment="创建人"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint(
            "app_id", "channel_type", "display_name", name="uq_wf_app_channel_name"
        ),
    )
    op.create_index("ix_wf_app_channels_tenant", "wf_app_channels", ["tenant_id", "is_enabled"])
    op.create_index("ix_wf_app_channels_app", "wf_app_channels", ["app_id", "is_enabled"])

    op.create_table(
        "wf_app_channel_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("channel_id", sa.Integer(), nullable=False, comment="渠道配置 ID"),
        sa.Column("app_id", sa.Integer(), nullable=False, comment="工作流应用 ID"),
        sa.Column(
            "external_message_id",
            sa.String(length=191),
            nullable=False,
            comment="平台侧消息 ID（幂等键）",
        ),
        sa.Column(
            "conversation_key",
            sa.String(length=191),
            nullable=False,
            server_default="",
            comment="会话隔离键",
        ),
        sa.Column("sender_id", sa.String(length=128), nullable=False, server_default="", comment="发送人 ID"),
        sa.Column("sender_name", sa.String(length=128), nullable=False, server_default="", comment="发送人昵称"),
        sa.Column(
            "message_type",
            sa.String(length=32),
            nullable=False,
            server_default="text",
            comment="入站消息类型",
        ),
        # 注意：TEXT 列不能带字面量默认值，MySQL 8.0 会报 1101
        # （BLOB/TEXT/JSON can't have a default value）。模型侧用的是 Python 默认值，
        # 插入时总会显式赋值，因此这里不设 server_default。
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
        sa.UniqueConstraint(
            "channel_id", "external_message_id", name="uq_wf_app_channel_message"
        ),
    )
    op.create_index(
        "ix_wf_app_channel_messages_channel", "wf_app_channel_messages", ["channel_id", "created_at"]
    )
    op.create_index(
        "ix_wf_app_channel_messages_app", "wf_app_channel_messages", ["app_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_wf_app_channel_messages_app", table_name="wf_app_channel_messages")
    op.drop_index("ix_wf_app_channel_messages_channel", table_name="wf_app_channel_messages")
    op.drop_table("wf_app_channel_messages")
    op.drop_index("ix_wf_app_channels_app", table_name="wf_app_channels")
    op.drop_index("ix_wf_app_channels_tenant", table_name="wf_app_channels")
    op.drop_table("wf_app_channels")
