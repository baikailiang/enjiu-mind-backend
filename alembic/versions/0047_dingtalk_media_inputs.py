"""钉钉渠道图片/文件输入映射。

Revision ID: 0047_dingtalk_media_inputs
Revises: 0046_dingtalk_channels
Create Date: 2026-10-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0047_dingtalk_media_inputs"
down_revision: str = "0046_dingtalk_channels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_app_dingtalk_channels",
        sa.Column(
            "image_field",
            sa.String(length=64),
            nullable=True,
            comment="接收钉钉图片的工作流图片参数名",
        ),
    )
    op.add_column(
        "wf_app_dingtalk_channels",
        sa.Column(
            "document_field",
            sa.String(length=64),
            nullable=True,
            comment="接收钉钉文件的工作流文档参数名",
        ),
    )


def downgrade() -> None:
    op.drop_column("wf_app_dingtalk_channels", "document_field")
    op.drop_column("wf_app_dingtalk_channels", "image_field")
