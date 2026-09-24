"""knowledge_import_tasks: 新增 LLM 生成的摘要与核心知识点列

Revision ID: 0020_add_task_summary
Revises: 0019_drop_ai_models_modality
Create Date: 2026-09-21

导入任务完成解析与向量化后，由后置任务用大模型为每份文档 / 音视频生成
「内容摘要」与「核心知识点」。两列均可空：生成失败、服务端关闭该能力
（SUMMARY_ENABLED=false）、以及迁移前导入的历史任务都保持 NULL，
读取方（API / 前端）一律按「未生成」处理，不报错。

幂等：升级前检查列是否已存在，重复执行不炸。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0020_add_task_summary"
down_revision: Union[str, None] = "0019_drop_ai_models_modality"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "knowledge_import_tasks"


def _has_column(column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    return column in {item["name"] for item in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    if not _has_column("summary"):
        op.add_column(
            _TABLE,
            sa.Column("summary", sa.Text(), nullable=True, comment="LLM 生成的内容摘要（Markdown，可空）"),
        )
    if not _has_column("key_points"):
        op.add_column(
            _TABLE,
            sa.Column(
                "key_points",
                sa.Text(),
                nullable=True,
                comment="LLM 提炼的核心知识点（JSON 字符串数组，可空）",
            ),
        )


def downgrade() -> None:
    if _has_column("summary"):
        op.drop_column(_TABLE, "summary")
    if _has_column("key_points"):
        op.drop_column(_TABLE, "key_points")
