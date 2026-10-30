"""会话轮次增加对外稳定记录 ID（record_uid）。

MaxKB 兼容适配层的 chat_record_id 需要跨 re_chat 稳定：重跑复用同一 record_uid 覆盖本轮。

Revision ID: 0051_conversation_turn_record_uid
Revises: 0050_app_channels
Create Date: 2026-10-28
"""
from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import op

revision: str = "0051_turn_record_uid"
down_revision: str = "0050_app_channels"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "wf_app_conversation_turns",
        sa.Column("record_uid", sa.String(length=36), nullable=True, comment="对外稳定记录 ID"),
    )
    op.create_unique_constraint(
        "uq_wf_app_conversation_turn_record_uid",
        "wf_app_conversation_turns",
        ["record_uid"],
    )
    # 存量轮次回填 UUID，保证历史记录接口能按稳定 ID 定位。
    connection = op.get_bind()
    rows = connection.execute(
        sa.text("SELECT id FROM wf_app_conversation_turns WHERE record_uid IS NULL")
    ).fetchall()
    for row in rows:
        connection.execute(
            sa.text("UPDATE wf_app_conversation_turns SET record_uid = :uid WHERE id = :id"),
            {"uid": str(uuid.uuid4()), "id": row[0]},
        )


def downgrade() -> None:
    op.drop_constraint(
        "uq_wf_app_conversation_turn_record_uid",
        "wf_app_conversation_turns",
        type_="unique",
    )
    op.drop_column("wf_app_conversation_turns", "record_uid")
