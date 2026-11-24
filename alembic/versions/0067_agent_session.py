"""会话记录 agent-engine 的 session_id。

Revision ID: 0067_agent_session
Revises: 0066_document_maps
Create Date: 2026-11-06

文档智能体续聊需要把平台会话映射到引擎 session；首轮由引擎创建后回写。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0067_agent_session"
down_revision: str = "0066_document_maps"
branch_labels = None
depends_on = None

_TABLE = "rag_conversations"
_COLUMN = "agent_session_id"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN in columns:
        return
    op.add_column(
        _TABLE,
        sa.Column(
            _COLUMN,
            sa.String(length=128),
            nullable=True,
            comment="agent-engine 会话 id；首轮创建后回写",
        ),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE not in set(inspector.get_table_names()):
        return
    columns = {column["name"] for column in inspector.get_columns(_TABLE)}
    if _COLUMN not in columns:
        return
    op.drop_column(_TABLE, _COLUMN)
