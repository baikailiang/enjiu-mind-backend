"""租户级 agent-engine 实例映射。

Revision ID: 0068_tenant_agent_engines
Revises: 0067_agent_session
Create Date: 2026-11-06

每个租户可绑定独立引擎；未绑定租户继续使用全局 AGENT_ENGINE_* 配置。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0068_tenant_agent_engines"
down_revision: str = "0067_agent_session"
branch_labels = None
depends_on = None

_TABLE = "agent_engine_instances"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if _TABLE not in tables:
        op.create_table(
            _TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("base_url", sa.String(length=512), nullable=False),
            sa.Column("token_encrypted", sa.Text(), nullable=False),
            sa.Column("agent_id", sa.String(length=128), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column(
                "created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.Column(
                "updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()
            ),
            sa.UniqueConstraint("tenant_id", name="uq_agent_engine_instance_tenant"),
        )
        op.create_index(
            "ix_agent_engine_instances_tenant_id", _TABLE, ["tenant_id"]
        )

    conversations = "rag_conversations"
    if conversations in tables:
        columns = {
            column["name"]
            for column in inspector.get_columns(conversations)
        }
        if "agent_engine_instance_id" not in columns:
            op.add_column(
                conversations,
                sa.Column(
                    "agent_engine_instance_id",
                    sa.Integer(),
                    nullable=True,
                    comment="该会话所在租户引擎实例 id；空表示全局实例",
                ),
            )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "rag_conversations" in tables:
        columns = {
            column["name"]
            for column in inspector.get_columns("rag_conversations")
        }
        if "agent_engine_instance_id" in columns:
            op.drop_column("rag_conversations", "agent_engine_instance_id")
    if _TABLE in tables:
        op.drop_table(_TABLE)
