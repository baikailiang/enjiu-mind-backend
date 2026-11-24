"""技能与概念的直接映射：`kg_skill_concept_link`。

Revision ID: 0058_kg_skill_concept_link
Revises: 0057_kg_ontology
Create Date: 2026-11-02

背景：差距分析原先只能按「技能所属标准」取概念，一个标准下的全部概念都会被
算成岗位要求，粒度粗且会引入无关概念。本表把技能与概念直接关联，投影为图上的
`(RequiredSkill)-[:REQUIRES_CONCEPT]->(IndustrySkillConcept)`；映射缺失的技能
仍回退到标准级，保证存量数据不丢。幂等创建。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0058_kg_skill_concept_link"
down_revision: str = "0057_kg_ontology"
branch_labels = None
depends_on = None

_TABLE = "kg_skill_concept_link"


def upgrade() -> None:
    if _TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                  comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=False,
                  server_default="0", comment="租户 id；0=平台级"),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=True, comment="更新时间"),
        sa.Column("skill_code", sa.String(255), nullable=False,
                  comment="技能 code（逻辑外键）"),
        sa.Column("concept_code", sa.String(255), nullable=False,
                  comment="概念 code（逻辑外键）"),
        sa.Column("release_id", sa.Integer(), nullable=True,
                  comment="最近一次发布记录 id"),
        sa.UniqueConstraint("tenant_id", "skill_code", "concept_code",
                            name="uq_kg_skill_concept"),
    )
    op.create_index("idx_kg_skill_concept_tenant", _TABLE, ["tenant_id"])


def downgrade() -> None:
    if _TABLE in set(sa.inspect(op.get_bind()).get_table_names()):
        op.drop_table(_TABLE)
