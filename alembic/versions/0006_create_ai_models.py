"""create ai_models

Revision ID: 0006_create_ai_models
Revises: 0005_import_task_worker
Create Date: 2026-08-31

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_create_ai_models"
down_revision: Union[str, None] = "0005_import_task_worker"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_models",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False, comment="主键"),
        sa.Column("name", sa.String(length=64), nullable=False, comment="显示名称，用户自己起的"),
        sa.Column(
            "model_type",
            sa.String(length=16),
            nullable=False,
            comment="用途：embedding/llm/vlm",
        ),
        sa.Column(
            "deploy_type", sa.String(length=16), nullable=False, comment="部署方式：local/cloud"
        ),
        sa.Column(
            "vendor",
            sa.String(length=32),
            nullable=False,
            server_default="",
            comment="云厂商标识（本地部署为空）",
        ),
        sa.Column(
            "model_name", sa.String(length=128), nullable=False, comment="调用时传给接口的模型名"
        ),
        sa.Column(
            "api_base",
            sa.String(length=255),
            nullable=False,
            comment="接口地址（选完厂商自动带出，可改）",
        ),
        sa.Column(
            "api_key", sa.Text(), nullable=False, comment="接口密钥；响应里一律脱敏后再返回"
        ),
        sa.Column("dimension", sa.Integer(), nullable=True, comment="向量维度，仅向量模型有意义"),
        sa.Column(
            "is_default",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
            comment="是否为该用途下的默认模型",
        ),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
            comment="是否启用",
        ),
        sa.Column(
            "remark", sa.String(length=255), nullable=False, server_default="", comment="备注"
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
            comment="创建时间",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
            comment="更新时间",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("model_type", "name", name="uq_ai_models_type_name"),
        comment="AI 模型登记表",
    )
    op.create_index("ix_ai_models_model_type", "ai_models", ["model_type"])


def downgrade() -> None:
    op.drop_index("ix_ai_models_model_type", table_name="ai_models")
    op.drop_table("ai_models")
