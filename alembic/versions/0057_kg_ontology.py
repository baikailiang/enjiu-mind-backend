"""静态本体词表：7 张规范化表 + 1 张发布记录。

Revision ID: 0057_kg_ontology
Revises: 0056_alignment_review
Create Date: 2026-11-02

背景：本体此前是 `seed_data.py` 代码常量，改词表要发版，也没有租户自定义词条
的位置。本迁移把权威源落到 MySQL（图谱静态层改为发布投影）：

- kg_industry_standard / kg_job_role / kg_required_skill / kg_skill_concept
- kg_skill_role_link / kg_concept_standard_link / kg_major_category
- kg_ontology_release（每次投影的版本与计数）

`tenant_id = 0` 表示平台级（全平台共享），非 0 表示租户自定义。所有表幂等创建。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0057_kg_ontology"
down_revision: str = "0056_alignment_review"
branch_labels = None
depends_on = None

_TABLES = (
    "kg_industry_standard",
    "kg_job_role",
    "kg_required_skill",
    "kg_skill_concept",
    "kg_skill_role_link",
    "kg_concept_standard_link",
    "kg_major_category",
    "kg_ontology_release",
)


def _tenant_columns() -> list[sa.Column]:
    return [
        sa.Column("tenant_id", sa.Integer(), nullable=False,
                  server_default="0", comment="租户 id；0=平台级"),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=True, comment="更新时间"),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    if "kg_industry_standard" not in existing:
        op.create_table(
            "kg_industry_standard",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            *_tenant_columns(),
            sa.Column("code", sa.String(255), nullable=False, comment="稳定编码"),
            sa.Column("name", sa.String(255), nullable=False, comment="标准名称"),
            sa.Column("version", sa.String(64), nullable=False, server_default="",
                      comment="版本"),
            sa.Column("issuer", sa.String(255), nullable=False, server_default="",
                      comment="发布机构"),
            sa.Column("source_url", sa.String(512), nullable=False,
                      server_default="", comment="权威来源链接"),
            sa.Column("effective_date", sa.String(32), nullable=False,
                      server_default="", comment="生效日期"),
            sa.Column("status", sa.String(16), nullable=False,
                      server_default="published",
                      comment="draft / published / deprecated"),
            sa.Column("major_categories", sa.Text(), nullable=False,
                      comment="适用专业大类（JSON 数组文本）"),
            sa.Column("release_id", sa.Integer(), nullable=True,
                      comment="最近一次发布记录 id"),
            sa.UniqueConstraint("tenant_id", "code",
                                name="uq_kg_standard_tenant_code"),
        )
        op.create_index("idx_kg_standard_tenant_status", "kg_industry_standard",
                        ["tenant_id", "status"])

    if "kg_job_role" not in existing:
        op.create_table(
            "kg_job_role",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            *_tenant_columns(),
            sa.Column("code", sa.String(255), nullable=False, comment="稳定编码"),
            sa.Column("name", sa.String(255), nullable=False, comment="岗位名称"),
            sa.Column("level", sa.String(16), nullable=False, server_default="L2",
                      comment="等级 L1/L2/L3"),
            sa.Column("description", sa.Text(), nullable=False, comment="岗位描述"),
            sa.Column("major_categories", sa.Text(), nullable=False,
                      comment="适用专业大类（JSON 数组文本）"),
            sa.Column("market_source", sa.String(255), nullable=False,
                      server_default="", comment="市场数据来源"),
            sa.Column("review_due_date", sa.String(32), nullable=False,
                      server_default="", comment="下次复核日期"),
            sa.Column("release_id", sa.Integer(), nullable=True,
                      comment="最近一次发布记录 id"),
            sa.UniqueConstraint("tenant_id", "code",
                                name="uq_kg_role_tenant_code"),
        )
        op.create_index("idx_kg_role_tenant_level", "kg_job_role",
                        ["tenant_id", "level"])

    if "kg_required_skill" not in existing:
        op.create_table(
            "kg_required_skill",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            *_tenant_columns(),
            sa.Column("code", sa.String(255), nullable=False, comment="稳定编码"),
            sa.Column("name", sa.String(255), nullable=False, comment="技能名称"),
            sa.Column("competency_level", sa.String(16), nullable=False,
                      server_default="L2", comment="等级 L1/L2/L3"),
            sa.Column("standard_code", sa.String(255), nullable=False,
                      server_default="", comment="所属标准 code"),
            sa.Column("release_id", sa.Integer(), nullable=True,
                      comment="最近一次发布记录 id"),
            sa.UniqueConstraint("tenant_id", "code",
                                name="uq_kg_skill_tenant_code"),
        )
        op.create_index("idx_kg_skill_tenant_standard", "kg_required_skill",
                        ["tenant_id", "standard_code"])

    if "kg_skill_concept" not in existing:
        op.create_table(
            "kg_skill_concept",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            *_tenant_columns(),
            sa.Column("code", sa.String(255), nullable=False, comment="稳定编码"),
            sa.Column("name", sa.String(255), nullable=False, comment="概念名称"),
            sa.Column("category", sa.String(64), nullable=False,
                      server_default="通用", comment="概念分类"),
            sa.Column("embedding_state", sa.String(16), nullable=False,
                      server_default="none", comment="none / ready / stale"),
            sa.Column("origin", sa.String(16), nullable=False,
                      server_default="seed", comment="seed / promoted"),
            sa.Column("embedding", sa.Text(), nullable=True,
                      comment="概念向量（JSON 数组文本）"),
            sa.Column("embedding_model", sa.String(64), nullable=False,
                      server_default="", comment="向量模型名"),
            sa.Column("release_id", sa.Integer(), nullable=True,
                      comment="最近一次发布记录 id"),
            sa.UniqueConstraint("tenant_id", "code",
                                name="uq_kg_concept_tenant_code"),
        )
        op.create_index("idx_kg_concept_tenant_state", "kg_skill_concept",
                        ["tenant_id", "embedding_state"])

    if "kg_skill_role_link" not in existing:
        op.create_table(
            "kg_skill_role_link",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            *_tenant_columns(),
            sa.Column("skill_code", sa.String(255), nullable=False,
                      comment="技能 code"),
            sa.Column("role_code", sa.String(255), nullable=False,
                      comment="岗位 code"),
            sa.Column("release_id", sa.Integer(), nullable=True,
                      comment="最近一次发布记录 id"),
            sa.UniqueConstraint("tenant_id", "skill_code", "role_code",
                                name="uq_kg_skill_role"),
        )
        op.create_index("idx_kg_skill_role_tenant", "kg_skill_role_link",
                        ["tenant_id"])

    if "kg_concept_standard_link" not in existing:
        op.create_table(
            "kg_concept_standard_link",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            *_tenant_columns(),
            sa.Column("concept_code", sa.String(255), nullable=False,
                      comment="概念 code"),
            sa.Column("standard_code", sa.String(255), nullable=False,
                      comment="标准 code"),
            sa.Column("release_id", sa.Integer(), nullable=True,
                      comment="最近一次发布记录 id"),
            sa.UniqueConstraint("tenant_id", "concept_code", "standard_code",
                                name="uq_kg_concept_standard"),
        )
        op.create_index("idx_kg_concept_standard_tenant",
                        "kg_concept_standard_link", ["tenant_id"])

    if "kg_major_category" not in existing:
        op.create_table(
            "kg_major_category",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            *_tenant_columns(),
            sa.Column("code", sa.String(64), nullable=False,
                      comment="专业大类/专业类编码"),
            sa.Column("name", sa.String(128), nullable=False,
                      comment="专业大类/专业类名称"),
            sa.Column("parent_code", sa.String(64), nullable=False,
                      server_default="", comment="上级编码（空=顶级）"),
            sa.Column("release_id", sa.Integer(), nullable=True,
                      comment="最近一次发布记录 id"),
            sa.UniqueConstraint("tenant_id", "code",
                                name="uq_kg_major_tenant_code"),
        )
        op.create_index("idx_kg_major_tenant_parent", "kg_major_category",
                        ["tenant_id", "parent_code"])

    if "kg_ontology_release" not in existing:
        op.create_table(
            "kg_ontology_release",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True,
                      comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False,
                      server_default="0", comment="发布范围；0=平台级"),
            sa.Column("status", sa.String(16), nullable=False,
                      server_default="pending",
                      comment="pending / projected / failed"),
            sa.Column("node_counts", sa.Text(), nullable=False,
                      comment="投影节点计数（JSON 文本）"),
            sa.Column("rel_counts", sa.Text(), nullable=False,
                      comment="投影关系计数（JSON 文本）"),
            sa.Column("vector_model", sa.String(64), nullable=False,
                      server_default="", comment="向量模型名"),
            sa.Column("fingerprint", sa.String(64), nullable=False,
                      server_default="", comment="词表内容指纹"),
            sa.Column("operator_id", sa.Integer(), nullable=True,
                      comment="操作人用户 id"),
            sa.Column("error", sa.Text(), nullable=False, comment="失败原因"),
            sa.Column("created_at", sa.DateTime(), nullable=False,
                      server_default=sa.func.now(), comment="创建时间"),
            sa.Column("updated_at", sa.DateTime(), nullable=True,
                      comment="更新时间"),
        )
        op.create_index("idx_kg_release_tenant_status", "kg_ontology_release",
                        ["tenant_id", "status", "id"])


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for table in reversed(_TABLES):
        if table in existing:
            op.drop_table(table)
