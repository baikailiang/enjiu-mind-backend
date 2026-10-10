"""模型登记表加租户归属：模型从「全局资源」收敛为「组织私有 + 平台级例外」。

加隔离之前 `ai_models` 没有任何归属字段，任一组织管理员新建的模型会立刻出现在
所有组织的模型列表里、并且能被别的组织调用（记录里带着 API Key 与接口地址）。
本次一并补上：

- `tenant_id`：归属租户；`0` = 平台级（全平台共享，只有超管可维护）。
  用 `NOT NULL DEFAULT 0` 而不是可空 —— MySQL 唯一索引里 NULL 互不相等，
  平台级的重名/重复登记会失去数据库兜底；同时 DEFAULT 0 让**存量行自动成为
  平台级**，正是它们原本的语义（隔离之前登记的都是全平台共享的），不需要回填判断。
- `owner_id`：创建人（可见性判定与界面标注用）。
- `visibility` / `scope_id`：租户内的可见性三档，取值与 `knowledge_bases` 一致
  （PUBLIC_TENANT / SCOPE / PRIVATE，空按 PUBLIC_TENANT 处理）。

两个唯一约束都要带 `tenant_id`，否则两个组织各配一个同厂商同模型会被 409 挡住 ——
那会让「隔离」反而变成「组织之间不能配同一个模型」。

Revision ID: 0032_model_tenant_scope
Revises: 0031_drop_org_owner
Create Date: 2026-10-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0032_model_tenant_scope"
down_revision: str = "0031_drop_org_owner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()

    bind.execute(sa.text(
        "ALTER TABLE ai_models "
        "ADD COLUMN tenant_id INT NOT NULL DEFAULT 0 "
        "COMMENT '所属租户；0=平台级（全平台共享，仅超管可维护）' AFTER id, "
        "ADD COLUMN owner_id INT NULL "
        "COMMENT '创建人（用户删除后置空）' AFTER tenant_id, "
        "ADD COLUMN visibility VARCHAR(16) NULL "
        "COMMENT '可见性：PUBLIC_TENANT/SCOPE/PRIVATE；空按 PUBLIC_TENANT 处理' "
        "AFTER owner_id, "
        "ADD COLUMN scope_id INT NULL "
        "COMMENT '范围组织 ID（visibility=SCOPE 时有效）' AFTER visibility"
    ))

    # 唯一约束重建：把 tenant_id 放进判定口径，并补两个查询要用的索引
    bind.execute(sa.text("ALTER TABLE ai_models DROP INDEX uq_ai_models_type_name"))
    bind.execute(sa.text("ALTER TABLE ai_models DROP INDEX uq_ai_models_identity"))
    bind.execute(sa.text(
        "ALTER TABLE ai_models "
        "ADD UNIQUE KEY uq_ai_models_type_name (tenant_id, model_type, name), "
        "ADD UNIQUE KEY uq_ai_models_identity "
        "(tenant_id, model_type, deploy_type, vendor, model_name, api_base), "
        "ADD KEY ix_ai_models_tenant_id (tenant_id), "
        "ADD KEY ix_ai_models_owner_id (owner_id)"
    ))


def downgrade() -> None:
    bind = op.get_bind()

    bind.execute(sa.text("ALTER TABLE ai_models DROP INDEX uq_ai_models_type_name"))
    bind.execute(sa.text("ALTER TABLE ai_models DROP INDEX uq_ai_models_identity"))

    # 回退前先把跨租户的重名/重复记录清理掉，否则旧的全局唯一约束加不上。
    # 保留每个 (用途, 名称) 里 id 最小的那条，其余删掉。
    bind.execute(sa.text(
        "DELETE m FROM ai_models m "
        "JOIN ai_models k ON k.model_type = m.model_type AND k.name = m.name "
        "AND k.id < m.id"
    ))
    bind.execute(sa.text(
        "DELETE m FROM ai_models m "
        "JOIN ai_models k ON k.model_type = m.model_type "
        "AND k.deploy_type = m.deploy_type AND k.vendor = m.vendor "
        "AND k.model_name = m.model_name AND k.api_base = m.api_base "
        "AND k.id < m.id"
    ))

    bind.execute(sa.text(
        "ALTER TABLE ai_models "
        "ADD UNIQUE KEY uq_ai_models_type_name (model_type, name), "
        "ADD UNIQUE KEY uq_ai_models_identity "
        "(model_type, deploy_type, vendor, model_name, api_base)"
    ))
    bind.execute(sa.text(
        "ALTER TABLE ai_models "
        "DROP INDEX ix_ai_models_tenant_id, "
        "DROP INDEX ix_ai_models_owner_id, "
        "DROP COLUMN scope_id, "
        "DROP COLUMN visibility, "
        "DROP COLUMN owner_id, "
        "DROP COLUMN tenant_id"
    ))
