"""任务治理：配额策略、每日用量与操作审计。

Revision ID: 0077_agent_task_governance
Revises: 0076_agent_task_watcher_lease
Create Date: 2026-11-11
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0077_agent_task_governance"
down_revision: str = "0076_agent_task_watcher_lease"
branch_labels = None
depends_on = None

_TASK_TABLE = "agent_tasks"
_POLICY_TABLE = "agent_task_quota_policies"
_USAGE_TABLE = "agent_task_usage_daily"
_AUDIT_TABLE = "agent_task_audit_logs"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "usage_counted_run_id" not in _columns(_TASK_TABLE):
        op.add_column(
            _TASK_TABLE,
            sa.Column(
                "usage_counted_run_id",
                sa.String(length=128),
                nullable=True,
                comment="已计入每日用量的 run id，防止重复记账",
            ),
        )

    tables = _tables()
    if _POLICY_TABLE not in tables:
        op.create_table(
            _POLICY_TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=False),
            sa.Column(
                "user_id",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="0=租户默认策略；>0=用户覆盖",
            ),
            sa.Column(
                "max_concurrent_runs",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="同时在跑任务上限；0=不限",
            ),
            sa.Column(
                "runs_per_day",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="每日启动运行上限；0=不限",
            ),
            sa.Column(
                "tokens_per_day",
                sa.BigInteger(),
                nullable=False,
                server_default="0",
                comment="每日 token 上限；0=不限",
            ),
            sa.Column(
                "max_creates_per_minute",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="每分钟创建任务上限；0=不限",
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
                comment="策略是否启用",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint(
                "tenant_id", "user_id", name="uq_agent_task_quota_tenant_user"
            ),
        )
        op.create_index(
            "ix_agent_task_quota_policies_tenant_id",
            _POLICY_TABLE,
            ["tenant_id"],
        )

    if _USAGE_TABLE not in tables:
        op.create_table(
            _USAGE_TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("usage_date", sa.Date(), nullable=False),
            sa.Column(
                "runs_started", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "tokens_used", sa.BigInteger(), nullable=False, server_default="0"
            ),
            sa.Column(
                "minute_epoch",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="最近一次创建所在的 Unix 分钟",
            ),
            sa.Column(
                "minute_count",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="该分钟内的创建次数",
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint(
                "tenant_id",
                "user_id",
                "usage_date",
                name="uq_agent_task_usage_tenant_user_date",
            ),
        )
        op.create_index(
            "ix_agent_task_usage_tenant_date",
            _USAGE_TABLE,
            ["tenant_id", "usage_date"],
        )
        op.create_index(
            "ix_agent_task_usage_daily_tenant_id", _USAGE_TABLE, ["tenant_id"]
        )
        op.create_index(
            "ix_agent_task_usage_daily_user_id", _USAGE_TABLE, ["user_id"]
        )

    if _AUDIT_TABLE not in tables:
        op.create_table(
            _AUDIT_TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=False),
            sa.Column(
                "user_id", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column("task_id", sa.Integer(), nullable=True),
            sa.Column("run_id", sa.String(length=128), nullable=True),
            sa.Column("event_type", sa.String(length=32), nullable=False),
            sa.Column(
                "tool_name",
                sa.String(length=128),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "action", sa.String(length=64), nullable=False, server_default=""
            ),
            sa.Column("args_json", sa.Text(), nullable=False),
            sa.Column(
                "result_status",
                sa.String(length=16),
                nullable=False,
                server_default="",
            ),
            sa.Column("detail_json", sa.Text(), nullable=False),
            sa.Column(
                "client_ip",
                sa.String(length=64),
                nullable=False,
                server_default="",
            ),
            sa.Column(
                "dedupe_key",
                sa.String(length=191),
                nullable=True,
                comment="引擎事件去重键；空值不参与唯一约束",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint("dedupe_key", name="uq_agent_task_audit_dedupe"),
        )
        op.create_index(
            "ix_agent_task_audit_tenant_created",
            _AUDIT_TABLE,
            ["tenant_id", "created_at"],
        )
        op.create_index(
            "ix_agent_task_audit_task_created", _AUDIT_TABLE, ["task_id", "created_at"]
        )
        op.create_index(
            "ix_agent_task_audit_user_created", _AUDIT_TABLE, ["user_id", "created_at"]
        )
        op.create_index(
            "ix_agent_task_audit_logs_tenant_id", _AUDIT_TABLE, ["tenant_id"]
        )
        op.create_index(
            "ix_agent_task_audit_logs_user_id", _AUDIT_TABLE, ["user_id"]
        )
        op.create_index(
            "ix_agent_task_audit_logs_task_id", _AUDIT_TABLE, ["task_id"]
        )
        op.create_index(
            "ix_agent_task_audit_logs_run_id", _AUDIT_TABLE, ["run_id"]
        )
        op.create_index(
            "ix_agent_task_audit_logs_event_type", _AUDIT_TABLE, ["event_type"]
        )
        op.create_index(
            "ix_agent_task_audit_logs_created_at", _AUDIT_TABLE, ["created_at"]
        )


def downgrade() -> None:
    tables = _tables()
    if _AUDIT_TABLE in tables:
        op.drop_table(_AUDIT_TABLE)
    if _USAGE_TABLE in tables:
        op.drop_table(_USAGE_TABLE)
    if _POLICY_TABLE in tables:
        op.drop_table(_POLICY_TABLE)
    if "usage_counted_run_id" in _columns(_TASK_TABLE):
        op.drop_column(_TASK_TABLE, "usage_counted_run_id")
