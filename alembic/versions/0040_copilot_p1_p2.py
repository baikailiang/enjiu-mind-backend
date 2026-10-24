"""Copilot P1/P2 ：增量编辑、事件重放、多轮会话与分轮撤销。

- 会话新增 scope/working_graph/last_seq/lease/turn_no；
- 新增事件表（SSE 断线重连与多 worker 的事实来源）；
- 新增消息表与轮次表（多轮对话、分轮撤销）。

Revision ID: 0040_copilot_p1_p2
Revises: 0039_wf_copilot_sessions
Create Date: 2026-10-22
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0040_copilot_p1_p2"
down_revision: str = "0039_wf_copilot_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_copilot_sessions",
        sa.Column("scope_node_id", sa.String(length=64), nullable=True, comment="节点级修改 scope"),
    )
    op.add_column(
        "wf_copilot_sessions",
        sa.Column("working_graph_json", sa.Text(), nullable=True, comment="预览中的完整图 DSL"),
    )
    op.add_column(
        "wf_copilot_sessions",
        sa.Column("last_seq", sa.Integer(), nullable=False, server_default="0", comment="事件序号游标"),
    )
    op.add_column(
        "wf_copilot_sessions",
        sa.Column("lease_owner", sa.String(length=64), nullable=True, comment="生成租约持有者"),
    )
    op.add_column(
        "wf_copilot_sessions",
        sa.Column("lease_until", sa.DateTime(), nullable=True, comment="生成租约到期"),
    )
    op.add_column(
        "wf_copilot_sessions",
        sa.Column("turn_no", sa.Integer(), nullable=False, server_default="0", comment="已应用轮次"),
    )

    op.create_table(
        "wf_copilot_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("session_id", sa.Integer(), nullable=False, comment="所属会话"),
        sa.Column("seq", sa.Integer(), nullable=False, comment="会话内递增序号"),
        sa.Column("event_type", sa.String(length=64), nullable=False, comment="SSE 事件名"),
        sa.Column("payload_json", sa.Text(), nullable=False, comment="事件 data JSON"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.UniqueConstraint("session_id", "seq", name="uq_wf_copilot_event_seq"),
        comment="AI 编排会话事件",
    )
    op.create_index("ix_wf_copilot_events_session", "wf_copilot_events", ["session_id", "seq"])

    op.create_table(
        "wf_copilot_messages",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("session_id", sa.Integer(), nullable=False, comment="所属会话"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("role", sa.String(length=16), nullable=False, comment="user / assistant"),
        sa.Column("content", sa.Text(), nullable=False, comment="消息正文"),
        sa.Column("turn_no", sa.Integer(), nullable=False, server_default="0", comment="轮次"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        comment="AI 编排多轮消息",
    )
    op.create_index("ix_wf_copilot_messages_session", "wf_copilot_messages", ["session_id", "id"])

    op.create_table(
        "wf_copilot_turns",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("session_id", sa.Integer(), nullable=False, comment="所属会话"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("turn_no", sa.Integer(), nullable=False, comment="轮次号"),
        sa.Column("prompt", sa.Text(), nullable=False, comment="本轮用户需求"),
        sa.Column("ops_json", sa.Text(), nullable=True, comment="本轮应用的图操作"),
        sa.Column("before_graph_json", sa.Text(), nullable=True, comment="本轮前完整图"),
        sa.Column("after_revision", sa.Integer(), nullable=True, comment="本轮提交后的 revision"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="applied", comment="applied/rejected/failed"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.UniqueConstraint("session_id", "turn_no", name="uq_wf_copilot_turn_no"),
        comment="AI 编排轮次快照",
    )
    op.create_index("ix_wf_copilot_turns_session", "wf_copilot_turns", ["session_id", "turn_no"])


def downgrade() -> None:
    op.drop_index("ix_wf_copilot_turns_session", table_name="wf_copilot_turns")
    op.drop_table("wf_copilot_turns")
    op.drop_index("ix_wf_copilot_messages_session", table_name="wf_copilot_messages")
    op.drop_table("wf_copilot_messages")
    op.drop_index("ix_wf_copilot_events_session", table_name="wf_copilot_events")
    op.drop_table("wf_copilot_events")
    op.drop_column("wf_copilot_sessions", "turn_no")
    op.drop_column("wf_copilot_sessions", "lease_until")
    op.drop_column("wf_copilot_sessions", "lease_owner")
    op.drop_column("wf_copilot_sessions", "last_seq")
    op.drop_column("wf_copilot_sessions", "working_graph_json")
    op.drop_column("wf_copilot_sessions", "scope_node_id")
