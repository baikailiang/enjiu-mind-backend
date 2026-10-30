"""分享页显示设置扩展（对齐 MaxKB 显示面板：标题色、语言、浮窗、引导图等）。

Revision ID: 0053_app_display_ext
Revises: 0052_app_ui_access
Create Date: 2026-10-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0053_app_display_ext"
down_revision: str = "0052_app_ui_access"
branch_labels = None
depends_on = None

FLOAT_DEFAULT = '{"side":"right","offsetX":24,"vside":"bottom","offsetY":24}'

APP_COLUMNS = (
    ("header_text_color", sa.String(32), "头部标题字体颜色", ""),
    ("locale", sa.String(16), "分享页语言", "zh-CN"),
    ("show_user_avatar", sa.Boolean(), "展示提问用户头像", "1"),
    ("show_assistant_avatar", sa.Boolean(), "展示 AI 回复头像", "1"),
    ("float_icon_url", sa.String(512), "浮窗入口图标", ""),
    ("float_position_json", sa.String(128), "浮窗图标默认位置 JSON", FLOAT_DEFAULT),
    ("float_draggable", sa.Boolean(), "浮窗图标可拖拽", "0"),
    ("show_execution_detail", sa.Boolean(), "展示执行详情", "0"),
    ("guide_image_url", sa.String(512), "浮窗引导图", ""),
    ("show_guide_image", sa.Boolean(), "浮窗展示引导图", "0"),
    ("allow_share_conversation", sa.Boolean(), "允许分享对话记录", "0"),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    app_columns = {col["name"] for col in inspector.get_columns("wf_workflow_apps")}
    for name, col_type, comment, default in APP_COLUMNS:
        if name in app_columns:
            continue
        op.add_column(
            "wf_workflow_apps",
            sa.Column(
                name,
                col_type,
                nullable=False,
                server_default=default,
                comment=comment,
            ),
        )


def downgrade() -> None:
    for name, _type, _comment, _default in reversed(APP_COLUMNS):
        op.drop_column("wf_workflow_apps", name)
