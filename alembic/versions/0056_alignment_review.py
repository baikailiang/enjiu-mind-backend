"""对齐待复核队列：补复核动作所需的列。

Revision ID: 0056_alignment_review
Revises: 0055_knowledge_chunks
Create Date: 2026-11-02
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0056_alignment_review"
down_revision: str = "0055_knowledge_chunks"
branch_labels = None
depends_on = None

# (列名, 类型, 注释, 默认值)；默认值为 None 表示可空
ALIGNMENT_COLUMNS = (
    ("kp_node_id", sa.String(255), "知识点在图里的节点 id", ""),
    ("degrade_reason", sa.String(255), "未对齐原因（向量不可用/未达阈值等）", ""),
    ("resolved_concept_id", sa.String(255), "复核关联到的概念 id", None),
    ("promoted", sa.Boolean(), "是否由晋升新建概念", "0"),
    ("reviewer_id", sa.Integer(), "复核人用户 id", None),
    ("reviewed_at", sa.DateTime(), "复核时间", None),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "kg_alignment_candidates" not in inspector.get_table_names():
        return
    existing = {
        col["name"] for col in inspector.get_columns("kg_alignment_candidates")
    }
    for name, col_type, comment, default in ALIGNMENT_COLUMNS:
        if name in existing:
            continue
        op.add_column(
            "kg_alignment_candidates",
            sa.Column(
                name,
                col_type,
                nullable=default is None,
                server_default=default,
                comment=comment,
            ),
        )


def downgrade() -> None:
    for name, _type, _comment, _default in reversed(ALIGNMENT_COLUMNS):
        op.drop_column("kg_alignment_candidates", name)