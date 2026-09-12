"""knowledge base level embedding model"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016_kb_embedding_model"
down_revision: Union[str, None] = "0015_import_task_result"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _add_column(table: str, column: sa.Column) -> None:
    inspector = sa.inspect(op.get_bind())
    names = {item["name"] for item in inspector.get_columns(table)}
    if column.name not in names:
        op.add_column(table, column)


def upgrade() -> None:
    _add_column(
        "knowledge_bases",
        sa.Column(
            "embedding_model_id",
            sa.Integer(),
            nullable=True,
            comment="本库使用的向量模型（ai_models.id）；空表示跟随模型中心的默认文本向量模型",
        ),
    )


def downgrade() -> None:
    # Downgrade is intentionally conservative for mixed-version deployments.
    pass
