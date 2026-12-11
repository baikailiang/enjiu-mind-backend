"""删除工作流功能的全部数据表（wf_*）。

工作流功能（含工作流应用、渠道、Copilot、运行记录）已整体移除，代码与部署
入口都不再引用这些表；表内数据此前已清空。这里直接把 23 张 wf_* 表删掉。

降级不恢复：应用代码已不存在工作流模型，重建空表没有意义。

Revision ID: 0108_drop_workflow_tables
Revises: 0107_drop_model_role_grants
Create Date: 2026-12-10
"""
from __future__ import annotations

from alembic import op

revision: str = "0108_drop_workflow_tables"
down_revision: str = "0107_drop_model_role_grants"
branch_labels = None
depends_on = None

TABLES = [
    "wf_app_channel_messages",
    "wf_app_channels",
    "wf_app_conversation_shares",
    "wf_app_conversation_turns",
    "wf_app_conversations",
    "wf_app_dingtalk_channels",
    "wf_app_feishu_channels",
    "wf_app_message_votes",
    "wf_copilot_events",
    "wf_copilot_messages",
    "wf_copilot_sessions",
    "wf_copilot_turns",
    "wf_dingtalk_messages",
    "wf_feishu_messages",
    "wf_input_assets",
    "wf_node_execution_logs",
    "wf_node_executions",
    "wf_tenant_members",
    "wf_tenants",
    "wf_workflow_apps",
    "wf_workflow_runs",
    "wf_workflow_versions",
    "wf_workflows",
]


def upgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP TABLE IF EXISTS `{table}`")


def downgrade() -> None:
    # 工作流功能已移除，不恢复表结构（应用代码不再引用这些表）
    pass
