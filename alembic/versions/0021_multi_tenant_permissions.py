"""多租户与组织层级权限：租户/组织表 + 业务表权限列 + 存量回填

Revision ID: 0021_multi_tenant_permissions
Revises: 0020_add_task_summary
Create Date: 2026-09-21

三维隔离元数据落到三张业务表（knowledge_bases / knowledge_import_tasks /
users）：tenant_id（租户隔离）、scope_type+scope_id（组织范围）、owner_id
（所有者）、visibility（可见性）。全部可空——存量行为由读取侧兜底为
「默认租户 + 全校公开」，随后这里直接把历史值回填齐（幂等，可重复执行）。

注意：向量库（Milvus）与图谱库（SQLite/Neo4j）的存量标签由各自的迁移脚本
处理（scripts/migrate_milvus_permissions.py / graph_store 建表时自动补列），
关系库这一步只管自己。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision: str = "0021_multi_tenant_permissions"
down_revision: Union[str, None] = "0020_add_task_summary"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_TENANT_ID = 1


def _has_table(table: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return table in inspector.get_table_names()


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return column in {item["name"] for item in inspector.get_columns(table)}


def _add_column_if_missing(table: str, column: str, definition: sa.Column) -> None:
    if not _has_column(table, column):
        op.add_column(table, definition)


def upgrade() -> None:
    # ── 新表：租户 / 组织 / 用户-组织归属 ─────────────────────────────
    if not _has_table("tenants"):
        op.create_table(
            "tenants",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(128), nullable=False, comment="租户名称"),
            sa.Column("is_default", sa.Integer(), nullable=False, server_default="0",
                      comment="是否默认租户（存量数据归属）"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    if not _has_table("org_units"):
        op.create_table(
            "org_units",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer(), nullable=False),
            sa.Column("unit_type", sa.String(32), nullable=False,
                      comment="组织类型：college/department/class/team"),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("parent_id", sa.Integer(), sa.ForeignKey("org_units.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_org_units_tenant", "org_units", ["tenant_id"])
        op.create_index("ix_org_units_tenant_type", "org_units", ["tenant_id", "unit_type"])
    if not _has_table("user_org_units"):
        op.create_table(
            "user_org_units",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("org_unit_id", sa.Integer(), sa.ForeignKey("org_units.id"), nullable=False),
            sa.UniqueConstraint("user_id", "org_unit_id", name="uq_user_org_unit"),
        )
        op.create_index("ix_user_org_units_user", "user_org_units", ["user_id"])

    # ── users：租户归属 ───────────────────────────────────────────────
    _add_column_if_missing(
        "users", "tenant_id",
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户；空表示默认租户"),
    )
    if not _index_exists("users", "ix_users_tenant"):
        op.create_index("ix_users_tenant", "users", ["tenant_id"])

    # ── knowledge_bases：三维隔离元数据 ──────────────────────────────
    for column, definition in (
        ("tenant_id", sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户；空表示默认租户")),
        ("scope_type", sa.Column("scope_type", sa.String(32), nullable=True, comment="范围类型")),
        ("scope_id", sa.Column("scope_id", sa.Integer(), nullable=True, comment="范围组织 ID")),
        ("owner_id", sa.Column("owner_id", sa.Integer(), nullable=True, comment="所有者（创建人）")),
        ("visibility", sa.Column("visibility", sa.String(16), nullable=True, comment="可见性")),
    ):
        _add_column_if_missing("knowledge_bases", column, definition)
    if not _index_exists("knowledge_bases", "ix_knowledge_bases_tenant"):
        op.create_index("ix_knowledge_bases_tenant", "knowledge_bases", ["tenant_id"])

    # ── knowledge_import_tasks：租户与上传人 ─────────────────────────
    _add_column_if_missing(
        "knowledge_import_tasks", "tenant_id",
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户；空表示默认租户"),
    )
    _add_column_if_missing(
        "knowledge_import_tasks", "owner_id",
        sa.Column("owner_id", sa.Integer(), nullable=True, comment="上传人（个人私有标记）"),
    )
    for column, definition in (
        ("scope_type", sa.Column("scope_type", sa.String(32), nullable=True, comment="范围类型；空表示跟随知识库")),
        ("scope_id", sa.Column("scope_id", sa.Integer(), nullable=True, comment="范围组织 ID")),
        ("visibility", sa.Column("visibility", sa.String(16), nullable=True, comment="可见性；空表示跟随知识库")),
    ):
        _add_column_if_missing("knowledge_import_tasks", column, definition)
    if not _index_exists("knowledge_import_tasks", "ix_knowledge_import_tasks_tenant"):
        op.create_index("ix_knowledge_import_tasks_tenant", "knowledge_import_tasks", ["tenant_id"])

    # ── 存量回填：默认租户 + 全校公开（幂等，只补 NULL）──────────────
    # 目的：防止存量数据在新模型下「不可查」。owner 留空表示「系统/历史导入」，
    # 读取侧对 NULL owner 的处理是「不算任何人的私有数据」→ 对应公开语义。
    bind = op.get_bind()
    existing = bind.execute(
        sa.text("SELECT COUNT(*) FROM tenants WHERE id = :id").bindparams(id=DEFAULT_TENANT_ID)
    ).scalar()
    if not existing:
        bind.execute(
            sa.text(
                "INSERT INTO tenants (id, name, is_default) VALUES (:id, :name, 1)"
            ).bindparams(id=DEFAULT_TENANT_ID, name="默认租户")
        )
    for table in ("users", "knowledge_bases", "knowledge_import_tasks"):
        if _has_table(table) and _has_column(table, "tenant_id"):
            bind.execute(
                sa.text(f"UPDATE {table} SET tenant_id = :tid WHERE tenant_id IS NULL")
                .bindparams(tid=DEFAULT_TENANT_ID)
            )
    if _has_column("knowledge_bases", "visibility"):
        bind.execute(
            sa.text(
                "UPDATE knowledge_bases SET visibility = 'PUBLIC_TENANT' "
                "WHERE visibility IS NULL"
            )
        )
    if _has_column("knowledge_import_tasks", "owner_id"):
        # 存量任务没有上传人记录，回填为 0（系统导入）；读取侧 0 不等于任何用户
        bind.execute(
            sa.text("UPDATE knowledge_import_tasks SET owner_id = 0 WHERE owner_id IS NULL")
        )


def _index_exists(table: str, index: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return index in {item["name"] for item in inspector.get_indexes(table)}


def downgrade() -> None:
    # 权限列保留不删（降级侧只需保证旧代码不读不写即可）；新表可删
    op.drop_table("user_org_units")
    op.drop_table("org_units")
    # tenants 保留（默认租户行无害）
