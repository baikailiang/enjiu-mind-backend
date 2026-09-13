"""workflow observability (wf_node_execution_logs + run error fields)

可观测性升级：
- 新表 wf_node_execution_logs：节点级执行明细与排错日志（入参/出参快照、
  错误分类、堆栈、排错建议、打点日志、重试计数等）；
- wf_workflow_runs 增加 error_node_id / error_code 失败定位列。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0018_workflow_observability"
down_revision: Union[str, None] = "0017_workflow_engine"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _table_exists(table: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return table in inspector.get_table_names()


def _add_column(table: str, column: sa.Column) -> None:
    inspector = sa.inspect(op.get_bind())
    names = {item["name"] for item in inspector.get_columns(table)}
    if column.name not in names:
        op.add_column(table, column)


def upgrade() -> None:
    _add_column("wf_workflow_runs", sa.Column("error_node_id", sa.String(64), nullable=True, comment="首个失败节点ID"))
    _add_column("wf_workflow_runs", sa.Column("error_code", sa.String(64), nullable=True, comment="错误分类码（见 errors.py）"))

    if not _table_exists("wf_node_execution_logs"):
        op.create_table(
            "wf_node_execution_logs",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="租户ID"),
            sa.Column("run_id", sa.Integer(), nullable=False, comment="运行记录ID"),
            sa.Column("node_id", sa.String(64), nullable=False, comment="节点ID（图内唯一）"),
            sa.Column("node_name", sa.String(128), nullable=False, server_default="", comment="节点名称"),
            sa.Column("node_type", sa.String(32), nullable=False, comment="节点类型"),
            sa.Column("sequence", sa.Integer(), nullable=False, server_default="0", comment="启动顺序号"),
            sa.Column("status", sa.String(16), nullable=False, server_default="running",
                      comment="状态 running/succeeded/failed/skipped"),
            sa.Column("inputs", sa.JSON(), nullable=True, comment="入参快照（上游解析后变量）"),
            sa.Column("outputs", sa.JSON(), nullable=True, comment="出参快照"),
            sa.Column("error_type", sa.String(64), nullable=True, comment="错误分类码（VARIABLE_NOT_FOUND 等）"),
            sa.Column("error_message", sa.Text(), nullable=True, comment="用户可读的简明错误提示"),
            sa.Column("stack_trace", sa.Text(), nullable=True, comment="完整后端异常堆栈"),
            sa.Column("error_suggestion", sa.Text(), nullable=True, comment="针对性排错建议"),
            sa.Column("error_detail", sa.JSON(), nullable=True, comment="结构化错误上下文"),
            sa.Column("execution_time_ms", sa.Integer(), nullable=False, server_default="0", comment="执行耗时(毫秒)"),
            sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0", comment="输入 Token"),
            sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0", comment="输出 Token"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0", comment="总 Token"),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0", comment="重试次数"),
            sa.Column("execution_metadata", sa.JSON(), nullable=True, comment="执行元数据（分支/模型等）"),
            sa.Column("step_logs", sa.JSON(), nullable=True, comment="节点内打点日志"),
            sa.Column("started_at", sa.DateTime(), nullable=True, comment="开始时间"),
            sa.Column("finished_at", sa.DateTime(), nullable=True, comment="结束时间"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index("ix_wf_node_exec_logs_tenant_run", "wf_node_execution_logs", ["tenant_id", "run_id"])


def downgrade() -> None:
    op.drop_table("wf_node_execution_logs")
    op.drop_column("wf_workflow_runs", "error_node_id")
    op.drop_column("wf_workflow_runs", "error_code")
