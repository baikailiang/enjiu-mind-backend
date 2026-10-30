"""分享页/嵌入页设置、公开访问控制与回答反馈。

Revision ID: 0052_app_ui_access
Revises: 0051_turn_record_uid
Create Date: 2026-10-28
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0052_app_ui_access"
down_revision: str = "0051_turn_record_uid"
branch_labels = None
depends_on = None

APP_COLUMNS = (
    ("prologue", sa.Text(), "开场白", None),
    ("theme_color", sa.String(32), "主题色", ""),
    ("logo_url", sa.String(512), "LOGO 地址", ""),
    ("background_url", sa.String(512), "聊天背景地址", ""),
    ("user_avatar_url", sa.String(512), "用户头像地址", ""),
    ("assistant_avatar_url", sa.String(512), "助手头像地址", ""),
    ("disclaimer_text", sa.Text(), "免责声明", None),
    ("show_source", sa.Boolean(), "展示知识来源", "1"),
    ("show_history", sa.Boolean(), "展示历史会话", "1"),
    ("show_reasoning", sa.Boolean(), "展示思考过程", "1"),
    ("access_code_hash", sa.String(64), "访问口令 SHA-256", None),
    ("access_code_plain", sa.String(64), "访问口令明文（仅管理员可见）", None),
    ("whitelist_enabled", sa.Boolean(), "启用 IP 白名单", "0"),
    ("whitelist_json", sa.Text(), "IP/CIDR 白名单 JSON", None),
    ("client_daily_limit", sa.Integer(), "每客户端每日运行上限", "0"),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    app_columns = {col["name"] for col in inspector.get_columns("wf_workflow_apps")}
    for name, col_type, comment, default in APP_COLUMNS:
        if name in app_columns:
            continue
        kwargs = {"nullable": name in ("access_code_hash", "access_code_plain"), "comment": comment}
        if default is not None:
            kwargs["server_default"] = default
        op.add_column("wf_workflow_apps", sa.Column(name, col_type, **kwargs))

    run_columns = {col["name"] for col in inspector.get_columns("wf_workflow_runs")}
    if "client_key" not in run_columns:
        op.add_column(
            "wf_workflow_runs",
            sa.Column("client_key", sa.String(length=64), nullable=True, comment="客户端标识（公开调用按 IP）"),
        )
    run_indexes = {idx["name"] for idx in inspector.get_indexes("wf_workflow_runs")}
    if "ix_wf_workflow_runs_client_key" not in run_indexes:
        op.create_index("ix_wf_workflow_runs_client_key", "wf_workflow_runs", ["client_key"])

    if "wf_app_message_votes" not in inspector.get_table_names():
        op.create_table(
            "wf_app_message_votes",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户 ID"),
            sa.Column("app_id", sa.Integer(), nullable=False, comment="应用 ID"),
            sa.Column("record_id", sa.String(length=64), nullable=False, comment="回答记录 ID"),
            sa.Column("vote", sa.String(length=8), nullable=False, comment="like/dislike"),
            sa.Column("reason", sa.Text(), nullable=False, comment="原因"),
            sa.Column("client_key", sa.String(length=64), nullable=False, server_default="", comment="客户端标识（IP）"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.UniqueConstraint("app_id", "record_id", "client_key", name="uq_wf_app_vote_client"),
        )
        op.create_index("ix_wf_app_votes_app_created", "wf_app_message_votes", ["app_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_wf_app_votes_app_created", table_name="wf_app_message_votes")
    op.drop_table("wf_app_message_votes")
    op.drop_index("ix_wf_workflow_runs_client_key", table_name="wf_workflow_runs")
    op.drop_column("wf_workflow_runs", "client_key")
    for name, _type, _comment, _default in reversed(APP_COLUMNS):
        op.drop_column("wf_workflow_apps", name)
