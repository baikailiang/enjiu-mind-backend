"""ai_models: 同一个模型只能登记一次（显示名称不参与判定）

Revision ID: 0007_ai_models_identity_unique
Revises: 0006_create_ai_models
Create Date: 2026-09-04

原来表上只有 (model_type, name) 唯一，于是改一个显示名称就能把同一个模型
再登记一遍——两条记录的部署方式、厂商、模型名、接口地址完全一样。
这里补上按「模型身份」的唯一约束。

约束里不含 api_key：同一个接口换把密钥仍然是同一个模型。
含 api_base：两台机器上各跑一个 bge-m3 确实是两回事。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_ai_models_identity_unique"
down_revision: Union[str, None] = "0006_create_ai_models"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CONSTRAINT_NAME = "uq_ai_models_identity"
IDENTITY_COLUMNS = ["model_type", "deploy_type", "vendor", "model_name", "api_base"]


def upgrade() -> None:
    # 库里已经有重复行时加唯一索引会失败，MySQL 的报错只给一句 Duplicate entry，
    # 看不出该删哪条。这里先自己查一遍，把冲突的记录连 id 和显示名一起报出来，
    # 让人能照着去模型中心删——迁移不替用户删数据。
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            """
            SELECT model_type, deploy_type, vendor, model_name, api_base,
                   COUNT(*) AS n,
                   GROUP_CONCAT(CONCAT(id, ':', name) ORDER BY id) AS records
            FROM ai_models
            GROUP BY model_type, deploy_type, vendor, model_name, api_base
            HAVING n > 1
            """
        )
    ).all()
    if rows:
        detail = "；".join(
            f"{r.model_type}/{r.deploy_type}/{r.vendor or '-'}/{r.model_name}"
            f" @ {r.api_base} 共 {r.n} 条（{r.records}）"
            for r in rows
        )
        raise RuntimeError(
            "ai_models 里存在重复登记的模型，无法加唯一约束。"
            "请先在「模型中心」删掉多余的那几条，只保留一条，然后重新执行迁移。"
            f"重复明细（id:显示名）——{detail}"
        )

    op.create_unique_constraint(CONSTRAINT_NAME, "ai_models", IDENTITY_COLUMNS)


def downgrade() -> None:
    op.drop_constraint(CONSTRAINT_NAME, "ai_models", type_="unique")
