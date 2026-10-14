"""对齐待复核队列表：`kg_alignment_candidates`。

背景：知识点与标准概念做向量对齐时，低于阈值的候选以前**直接丢弃** ——
`AlignmentResult.candidates` 只在内存里活一次，`build_for_task` 的返回值又随
`result_json` 一起在任务删除时消失。于是「差一点就能对上」的知识点永远没人看得到，
`aligned` 计数也长期偏低。

本次把未命中的候选落库成一张**有状态**的队列表（pending → approved / rejected），
让它独立于任务存活，并支持按租户查询复核。

Revision ID: 0033_kg_alignment_candidates
Revises: 0032_model_tenant_scope
Create Date: 2026-10-12
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0033_kg_alignment_candidates"
down_revision: str = "0032_model_tenant_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "kg_alignment_candidates",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        # 0 = 平台级（与 ai_models 等表的约定一致）
        sa.Column("tenant_id", sa.Integer(), nullable=False,
                  server_default="0"),
        sa.Column("kb_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False,
                  server_default=""),
        sa.Column("text", sa.Text(), nullable=False),
        # 候选概念：[{"concept_id","concept_name","similarity"}] 的 JSON 文本。
        # ⚠️ 不能给 server_default —— MySQL 不允许 TEXT/BLOB/JSON 列带默认值
        # （1101）。默认值由 ORM 侧的 Python 默认给。
        sa.Column("candidates", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False,
                  server_default="pending"),
        sa.Column("remark", sa.String(length=255), nullable=False,
                  server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    # 队列页按「租户 + 状态 + id 倒序」翻页
    op.create_index(
        "idx_kg_align_tenant_status", "kg_alignment_candidates",
        ["tenant_id", "status", "id"], unique=False)
    op.create_index(
        "idx_kg_align_task", "kg_alignment_candidates",
        ["task_id"], unique=False)


def downgrade() -> None:
    op.drop_index("idx_kg_align_task", table_name="kg_alignment_candidates")
    op.drop_index("idx_kg_align_tenant_status",
                  table_name="kg_alignment_candidates")
    op.drop_table("kg_alignment_candidates")
