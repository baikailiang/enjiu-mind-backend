"""知识库分类改为目录树。

Revision ID: 0063_kb_category_tree
Revises: 0062_kb_category
Create Date: 2026-11-03

- 新增 knowledge_categories 分类目录表；
- knowledge_bases 增加 category_id；
- 把已有的 category 字符串自动迁移成根分类并回填 category_id。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0063_kb_category_tree"
down_revision: str = "0062_kb_category"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "knowledge_categories" not in tables:
        op.create_table(
            "knowledge_categories",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
            sa.Column("tenant_id", sa.Integer(), nullable=False, comment="所属租户"),
            sa.Column("parent_id", sa.Integer(), nullable=True, comment="父分类"),
            sa.Column("name", sa.String(length=64), nullable=False, comment="分类名称"),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0", comment="排序"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="创建时间"),
            sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="更新时间"),
            sa.UniqueConstraint("tenant_id", "parent_id", "name", name="uq_tenant_category_name"),
        )
        op.create_index("ix_knowledge_categories_tenant", "knowledge_categories", ["tenant_id"])
        op.create_index("ix_knowledge_categories_parent", "knowledge_categories", ["parent_id"])

    columns = {column["name"] for column in inspector.get_columns("knowledge_bases")}
    if "category_id" not in columns:
        op.add_column(
            "knowledge_bases",
            sa.Column("category_id", sa.Integer(), nullable=True, comment="所属分类目录节点"),
        )
        op.create_index("ix_knowledge_bases_category_id", "knowledge_bases", ["category_id"])

    # 存量 category 字符串 -> 根分类
    rows = bind.execute(
        sa.text(
            "SELECT DISTINCT tenant_id, category FROM knowledge_bases "
            "WHERE category IS NOT NULL AND TRIM(category) <> ''"
        )
    ).fetchall()
    for tenant_id, category in rows:
        tenant = int(tenant_id or 1)
        name = str(category).strip()[:64]
        existing = bind.execute(
            sa.text(
                "SELECT id FROM knowledge_categories "
                "WHERE tenant_id = :tenant AND parent_id IS NULL AND name = :name LIMIT 1"
            ),
            {"tenant": tenant, "name": name},
        ).scalar()
        if existing is None:
            bind.execute(
                sa.text(
                    "INSERT INTO knowledge_categories (tenant_id, parent_id, name, sort_order) "
                    "VALUES (:tenant, NULL, :name, 0)"
                ),
                {"tenant": tenant, "name": name},
            )
            existing = bind.execute(
                sa.text(
                    "SELECT id FROM knowledge_categories "
                    "WHERE tenant_id = :tenant AND parent_id IS NULL AND name = :name LIMIT 1"
                ),
                {"tenant": tenant, "name": name},
            ).scalar()
        bind.execute(
            sa.text(
                "UPDATE knowledge_bases SET category_id = :category_id "
                "WHERE tenant_id = :tenant AND category = :name AND category_id IS NULL"
            ),
            {"category_id": int(existing), "tenant": tenant, "name": name},
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("knowledge_bases")}
    if "category_id" in columns:
        op.drop_index("ix_knowledge_bases_category_id", table_name="knowledge_bases")
        op.drop_column("knowledge_bases", "category_id")
    if "knowledge_categories" in set(inspector.get_table_names()):
        op.drop_index("ix_knowledge_categories_parent", table_name="knowledge_categories")
        op.drop_index("ix_knowledge_categories_tenant", table_name="knowledge_categories")
        op.drop_table("knowledge_categories")
