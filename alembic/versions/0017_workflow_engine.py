"""workflow engine tables (wf_*)

多租户工作流模块：
- wf_tenants / wf_tenant_members     租户与成员绑定
- wf_workflows                       工作流定义（草稿图 + 发布图快照）
- wf_workflow_versions               发布版本历史（回滚用）
- wf_workflow_runs                   运行记录
- wf_node_executions                 节点级执行记录

所有业务表带 tenant_id 并建立以 tenant_id 为首列的索引，查询强制租户过滤。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0017_workflow_engine"
down_revision: Union[str, None] = "0016_kb_embedding_model"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(table: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return table in inspector.get_table_names()


def upgrade() -> None:
    if not _table_exists("wf_tenants"):
        op.create_table(
            "wf_tenants",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("name", sa.String(128), nullable=False, comment="租户名称"),
            sa.Column("code", sa.String(64), nullable=False, comment="租户编码（全局唯一）"),
            sa.Column("description", sa.String(512), nullable=False, server_default="", comment="描述"),
            sa.Column("created_by", sa.Integer(), nullable=False, comment="创建人用户ID"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="更新时间"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("code"),
        )
        op.create_index("ix_wf_tenants_code", "wf_tenants", ["code"], unique=True)
        op.create_index("ix_wf_tenants_created_by", "wf_tenants", ["created_by"])

    if not _table_exists("wf_tenant_members"):
        op.create_table(
            "wf_tenant_members",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户ID"),
            sa.Column("user_id", sa.Integer(), nullable=False, comment="用户ID"),
            sa.Column("role", sa.String(32), nullable=False, server_default="owner", comment="角色 owner/admin/member"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("tenant_id", "user_id", name="uq_wf_tenant_member"),
        )
        op.create_index("ix_wf_tenant_members_user", "wf_tenant_members", ["user_id"])

    if not _table_exists("wf_workflows"):
        op.create_table(
            "wf_workflows",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户ID"),
            sa.Column("name", sa.String(128), nullable=False, comment="工作流名称"),
            sa.Column("description", sa.String(512), nullable=False, server_default="", comment="描述"),
            sa.Column("icon", sa.String(32), nullable=False, server_default="🧩", comment="图标"),
            sa.Column("graph_dsl", sa.JSON(), nullable=True, comment="草稿图 DSL"),
            sa.Column("version", sa.Integer(), nullable=False, server_default="0", comment="已发布版本号"),
            sa.Column("is_published", sa.Boolean(), nullable=False, server_default="0", comment="草稿是否已发布（草稿与发布图一致）"),
            sa.Column("published_graph_dsl", sa.JSON(), nullable=True, comment="已发布图 DSL 快照"),
            sa.Column("published_at", sa.DateTime(), nullable=True, comment="最近发布时间"),
            sa.Column("created_by", sa.Integer(), nullable=False, comment="创建人用户ID"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="更新时间"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_wf_workflows_created_by", "wf_workflows", ["created_by"])
        op.create_index("ix_wf_workflows_tenant_updated", "wf_workflows", ["tenant_id", "updated_at"])

    if not _table_exists("wf_workflow_versions"):
        op.create_table(
            "wf_workflow_versions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户ID"),
            sa.Column("workflow_id", sa.Integer(), nullable=False, comment="工作流ID"),
            sa.Column("version", sa.Integer(), nullable=False, comment="版本号"),
            sa.Column("graph_dsl", sa.JSON(), nullable=False, comment="该版本图 DSL"),
            sa.Column("note", sa.String(255), nullable=False, server_default="", comment="版本说明"),
            sa.Column("created_by", sa.Integer(), nullable=False, comment="发布人用户ID"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("workflow_id", "version", name="uq_wf_workflow_version"),
        )
        op.create_index("ix_wf_workflow_versions_tenant", "wf_workflow_versions", ["tenant_id", "workflow_id"])

    if not _table_exists("wf_workflow_runs"):
        op.create_table(
            "wf_workflow_runs",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户ID"),
            sa.Column("workflow_id", sa.Integer(), nullable=False, comment="工作流ID"),
            sa.Column("workflow_version_id", sa.Integer(), nullable=True, comment="运行的版本快照ID"),
            sa.Column("source", sa.String(16), nullable=False, server_default="published", comment="图来源 draft/published"),
            sa.Column("trigger", sa.String(16), nullable=False, server_default="api", comment="触发方式 debug/api/single_node"),
            sa.Column("status", sa.String(16), nullable=False, server_default="running", comment="状态 running/succeeded/failed/stopped"),
            sa.Column("inputs", sa.JSON(), nullable=True, comment="运行输入"),
            sa.Column("outputs", sa.JSON(), nullable=True, comment="运行输出（End 节点聚合）"),
            sa.Column("error_message", sa.Text(), nullable=True, comment="失败原因"),
            sa.Column("elapsed_time", sa.Float(), nullable=False, server_default="0", comment="总耗时(秒)"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0", comment="总 Token 消耗"),
            sa.Column("node_count", sa.Integer(), nullable=False, server_default="0", comment="节点总数"),
            sa.Column("created_by", sa.Integer(), nullable=False, comment="触发人用户ID"),
            sa.Column("started_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="开始时间"),
            sa.Column("finished_at", sa.DateTime(), nullable=True, comment="结束时间"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_wf_workflow_runs_created_by", "wf_workflow_runs", ["created_by"])
        op.create_index("ix_wf_workflow_runs_tenant_wf", "wf_workflow_runs", ["tenant_id", "workflow_id", "created_at"])

    if not _table_exists("wf_node_executions"):
        op.create_table(
            "wf_node_executions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户ID"),
            sa.Column("run_id", sa.Integer(), nullable=False, comment="运行记录ID"),
            sa.Column("node_id", sa.String(64), nullable=False, comment="节点ID（图内唯一）"),
            sa.Column("node_type", sa.String(32), nullable=False, comment="节点类型"),
            sa.Column("title", sa.String(128), nullable=False, server_default="", comment="节点标题"),
            sa.Column("sequence", sa.Integer(), nullable=False, server_default="0", comment="启动顺序号"),
            sa.Column("status", sa.String(16), nullable=False, server_default="running",
                      comment="状态 running/succeeded/failed/skipped"),
            sa.Column("inputs", sa.JSON(), nullable=True, comment="节点输入快照"),
            sa.Column("outputs", sa.JSON(), nullable=True, comment="节点输出快照"),
            sa.Column("error_message", sa.Text(), nullable=True, comment="失败原因"),
            sa.Column("elapsed_time", sa.Float(), nullable=False, server_default="0", comment="耗时(秒)"),
            sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0", comment="输入 Token"),
            sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0", comment="输出 Token"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0", comment="总 Token"),
            sa.Column("execution_metadata", sa.JSON(), nullable=True, comment="执行元数据（分支/模型等）"),
            sa.Column("started_at", sa.DateTime(), nullable=True, comment="开始时间"),
            sa.Column("finished_at", sa.DateTime(), nullable=True, comment="结束时间"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_wf_node_executions_tenant_run", "wf_node_executions", ["tenant_id", "run_id"])


def downgrade() -> None:
    op.drop_table("wf_node_executions")
    op.drop_table("wf_workflow_runs")
    op.drop_table("wf_workflow_versions")
    op.drop_table("wf_workflows")
    op.drop_table("wf_tenant_members")
    op.drop_table("wf_tenants")
