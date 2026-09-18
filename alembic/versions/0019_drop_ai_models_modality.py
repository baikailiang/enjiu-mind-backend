"""ai_models: 移除向量模型的模态（modality）

Revision ID: 0019_drop_ai_models_modality
Revises: 0018_workflow_observability
Create Date: 2026-09-18

项目里的向量模型一律按文本向量对待：知识库链路（入库与检索）只用文本向量，
阿里云的多模态向量调用（DashScope 的 MultiModalEmbedding）已一并删除，多模态
向量那套没有消费方。模态这个字段随之失去意义——「激活组」不再按它分组，模型
目录也不再下发它。

0018 之前的库里这个列可能带着 'text' / 'multimodal' 的值，一起随列删掉。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0019_drop_ai_models_modality"
down_revision: Union[str, None] = "0018_workflow_observability"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return column in {item["name"] for item in inspector.get_columns(table)}


def upgrade() -> None:
    if _has_column("ai_models", "modality"):
        op.drop_column("ai_models", "modality")


def downgrade() -> None:
    if not _has_column("ai_models", "modality"):
        op.add_column(
            "ai_models",
            sa.Column(
                "modality",
                sa.String(length=16),
                nullable=False,
                server_default="",
                comment="向量模型吃什么内容：text/multimodal；另两类为空",
            ),
        )
