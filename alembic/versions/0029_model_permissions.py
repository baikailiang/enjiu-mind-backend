"""把模型中心纳入权限体系：灌入 model.* 权限码并挂到内置角色上。

模型中心此前完全没有权限门控（菜单是静态的、4 个端点只校验登录）。本迁移只
做一件事——把「模型」作为一种资源登记进权限目录，并给三个内置角色补上对应
权限，让角色页的权限矩阵能显示「模型」分组、数据侧与运行时兜底表一致。

运行时判定不读这里：模型是全局资源（ai_models 无 tenant_id），判定轴是用户在
本组织的角色（tenant_role），映射写在 permission_service 的
`_TENANT_ROLE_MODEL_PERMISSIONS` 里。本迁移灌入的角色权限仅供展示与一致性。

Revision ID: 0029_model_permissions
Revises: 0028_tenant_members_split
Create Date: 2026-10-09
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0029_model_permissions"
down_revision: str = "0028_tenant_members_split"
branch_labels = None
depends_on = None

# 权限目录新增项（code, resource, action, description, scoped）
PERMISSIONS = [
    ("model.read", "model", "read", "查看模型中心与模型列表", True),
    ("model.create", "model", "create", "新增模型", True),
    ("model.update", "model", "update", "修改模型、设为默认", True),
    ("model.delete", "model", "delete", "删除模型", True),
]

# 内置角色 → 追加的权限（不动 0024 已有的 kb.* 权限）
ROLE_PERMISSIONS = {
    "owner": ["model.read", "model.create", "model.update", "model.delete"],
    "editor": ["model.read"],
    "viewer": ["model.read"],
}


def upgrade() -> None:
    bind = op.get_bind()

    # 1. 权限目录：登记 model.* （幂等）
    for code, resource, action, desc, scoped in PERMISSIONS:
        exists = bind.execute(
            sa.text("SELECT 1 FROM permissions WHERE code = :c"), {"c": code}
        ).first()
        if exists:
            continue
        bind.execute(
            sa.text(
                "INSERT INTO permissions (code, resource, action, description, scoped) "
                "VALUES (:c, :r, :a, :d, :s)"
            ),
            {"c": code, "r": resource, "a": action, "d": desc, "s": 1 if scoped else 0},
        )

    # 2. 内置角色补权限（幂等）
    for role_code, perms in ROLE_PERMISSIONS.items():
        role_id = bind.execute(
            sa.text("SELECT id FROM roles WHERE code = :c AND tenant_id IS NULL"),
            {"c": role_code},
        ).scalar()
        if role_id is None:
            continue
        for perm in perms:
            exists = bind.execute(
                sa.text(
                    "SELECT 1 FROM role_permissions "
                    "WHERE role_id = :rid AND permission_code = :p"
                ),
                {"rid": role_id, "p": perm},
            ).first()
            if exists:
                continue
            bind.execute(
                sa.text(
                    "INSERT INTO role_permissions (role_id, permission_code) "
                    "VALUES (:rid, :p)"
                ),
                {"rid": role_id, "p": perm},
            )


def downgrade() -> None:
    bind = op.get_bind()
    codes = [c for c, *_ in PERMISSIONS]
    for code in codes:
        bind.execute(
            sa.text("DELETE FROM role_permissions WHERE permission_code = :p"), {"p": code}
        )
        bind.execute(sa.text("DELETE FROM permissions WHERE code = :c"), {"c": code})