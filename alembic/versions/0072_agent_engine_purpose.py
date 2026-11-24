"""agent_engine_instances 增加用途，允许同一租户 document/task 两行。

Revision ID: 0072_agent_engine_purpose
Revises: 0071_agent_tasks
Create Date: 2026-11-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0072_agent_engine_purpose"
down_revision: str = "0071_agent_tasks"
branch_labels = None
depends_on = None

_TABLE = "agent_engine_instances"
_OLD_UNIQUE = "uq_agent_engine_instance_tenant"
_NEW_UNIQUE = "uq_agent_engine_instance_tenant_purpose"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if "purpose" not in columns:
        op.add_column(
            _TABLE,
            sa.Column(
                "purpose",
                sa.String(length=16),
                nullable=False,
                server_default="document",
                comment="引擎用途：document | task",
            ),
        )

    indexes = {item["name"] for item in inspector.get_indexes(_TABLE)}
    uniques = {item["name"] for item in inspector.get_unique_constraints(_TABLE)}
    if _OLD_UNIQUE in indexes:
        op.drop_index(_OLD_UNIQUE, table_name=_TABLE)
    elif _OLD_UNIQUE in uniques:
        op.drop_constraint(_OLD_UNIQUE, _TABLE, type_="unique")

    inspector = sa.inspect(bind)
    uniques = {item["name"] for item in inspector.get_unique_constraints(_TABLE)}
    indexes = {item["name"] for item in inspector.get_indexes(_TABLE)}
    if _NEW_UNIQUE not in uniques and _NEW_UNIQUE not in indexes:
        op.create_unique_constraint(_NEW_UNIQUE, _TABLE, ["tenant_id", "purpose"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    indexes = {item["name"] for item in inspector.get_indexes(_TABLE)}
    uniques = {item["name"] for item in inspector.get_unique_constraints(_TABLE)}
    if _NEW_UNIQUE in indexes:
        op.drop_index(_NEW_UNIQUE, table_name=_TABLE)
    elif _NEW_UNIQUE in uniques:
        op.drop_constraint(_NEW_UNIQUE, _TABLE, type_="unique")
    op.drop_column(_TABLE, "purpose")
    op.create_unique_constraint(_OLD_UNIQUE, _TABLE, ["tenant_id"])
