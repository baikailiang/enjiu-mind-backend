"""工作流 AI 编排会话表。

纯新增一张表，不改动既有工作流表：
- 一次自然语言生成 → 一条会话 + 一个新建草稿工作流；
- 记录提示词、状态、base_revision、模型与 token，便于审计/复现；
- 最终 DSL 写回 wf_workflows.graph_dsl，不在这里重复存整图。

Revision ID: 0039_wf_copilot_sessions
Revises: 0038_wf_input_assets
Create Date: 2026-10-22
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0039_wf_copilot_sessions"
down_revision: str = "0038_wf_input_assets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wf_copilot_sessions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
        sa.Column("workflow_id", sa.Integer(), nullable=False, comment="目标工作流"),
        sa.Column("user_id", sa.Integer(), nullable=False, comment="发起人"),
        sa.Column("client_session_id", sa.String(length=64), nullable=True, comment="前端幂等键"),
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="create", comment="create/edit"),
        sa.Column("prompt", sa.Text(), nullable=False, comment="用户自然语言需求"),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="pending",
            comment="pending/running/committed/failed/cancelled",
        ),
        sa.Column("base_revision", sa.Integer(), nullable=False, server_default="0", comment="生成基于的工作流 revision"),
        sa.Column("model_name", sa.String(length=128), nullable=True, comment="生成模型"),
        sa.Column("plan_json", sa.Text(), nullable=True, comment="最终结构化计划/DSL"),
        sa.Column("node_count", sa.Integer(), nullable=False, server_default="0", comment="生成节点数"),
        sa.Column("edge_count", sa.Integer(), nullable=False, server_default="0", comment="生成连线数"),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0", comment="输入 token"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0", comment="输出 token"),
        sa.Column("error_code", sa.String(length=64), nullable=True, comment="失败分类码"),
        sa.Column("error_message", sa.String(length=1000), nullable=True, comment="失败原因"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.Column("finished_at", sa.DateTime(), nullable=True, comment="结束时间"),
        sa.UniqueConstraint(
            "tenant_id", "user_id", "client_session_id", name="uq_wf_copilot_session_client"
        ),
        comment="工作流 AI 编排会话",
    )
    op.create_index(
        "ix_wf_copilot_sessions_user_time",
        "wf_copilot_sessions",
        ["tenant_id", "user_id", "created_at"],
    )
    op.create_index(
        "ix_wf_copilot_sessions_workflow",
        "wf_copilot_sessions",
        ["workflow_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_wf_copilot_sessions_workflow", table_name="wf_copilot_sessions")
    op.drop_index("ix_wf_copilot_sessions_user_time", table_name="wf_copilot_sessions")
    op.drop_table("wf_copilot_sessions")
