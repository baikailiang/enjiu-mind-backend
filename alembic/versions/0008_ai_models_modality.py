"""ai_models: 存下向量模型的模态（text/multimodal）

Revision ID: 0008_ai_models_modality
Revises: 0007_ai_models_identity_unique
Create Date: 2026-09-07

模态原来只在厂商目录里，前端按模型名回查才知道一条记录是文本还是多模态。
两个问题：手填的模型名目录里查不到（列表上就没有标记），而且后端做「激活」
校验时拿不到这个值——文本向量和多模态向量建出来的集合互不通用，激活时
必须挡住跨模态替换，那就得把它存下来。

存量数据按模型名回目录补齐；查不到的留空，表示「未知」，界面上不标。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008_ai_models_modality"
down_revision: Union[str, None] = "0007_ai_models_identity_unique"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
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

    # 存量记录按模型名回目录补齐。放在迁移里而不是让代码兜底：
    # 兜底逻辑要长期留在读路径上，而这件事只需要做一次。
    from app.services import model_catalog

    known: dict[str, str] = {}
    for choice in model_catalog.LOCAL_EMBEDDING_MODELS:
        known[choice.value] = choice.modality
    for per_type in model_catalog.VENDOR_MODELS.values():
        for choice in per_type.get("embedding", []):
            known[choice.value] = choice.modality

    conn = op.get_bind()
    for model_name, modality in known.items():
        conn.execute(
            sa.text(
                "UPDATE ai_models SET modality = :modality "
                "WHERE model_type = 'embedding' AND model_name = :model_name"
            ),
            {"modality": modality, "model_name": model_name},
        )


def downgrade() -> None:
    op.drop_column("ai_models", "modality")