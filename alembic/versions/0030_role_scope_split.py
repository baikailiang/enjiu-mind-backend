"""把「知识库角色」与「模型角色」按作用域拆成两套互不相干的角色。

此前 kb.* 与 model.* 混在同一批内置角色上（owner/editor/viewer），
导致角色矩阵里两类权限挤一张表、知识库成员管理能选到带 model.* 的角色，
而模型判定又不读 role_permissions —— 结果是「角色里的 model.* 是死权限」。

本迁移落地作用域拆分：
1. `roles` 增加 `scope`（kb / org），存量行默认 kb；
2. `tenant_members` 增加 `org_role_code`（成员持有的模型角色 code，空=回落映射）；
3. 内置 kb 角色 owner/editor/viewer 标注 kb，并**删掉它们身上的全部 model.***；
4. 新增内置 org 角色 org_owner / org_admin / org_member（scope=org，承载 model.*）；
5. 历史自定义角色（tenant_id IS NOT NULL）按既定决策**直接删除重建**：
   先删引用它们的 grants，再删 role_permissions，最后删 roles 行。

Revision ID: 0030_role_scope_split
Revises: 0029_model_permissions
Create Date: 2026-10-10
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0030_role_scope_split"
down_revision: str = "0029_model_permissions"
branch_labels = None
depends_on = None

# 模型中心权限码
MODEL_PERM_CODES = ("model.read", "model.create", "model.update", "model.delete")
MODEL_READONLY = ("model.read",)

#: 内置 kb 角色（scope=kb）
KB_ROLE_CODES = ("owner", "editor", "viewer")

#: 内置 org 角色 (code, name, description, permissions)
BUILTIN_ORG_ROLES = [
    ("org_owner", "所有者(模型)", "模型中心全部权限", MODEL_PERM_CODES),
    ("org_admin", "模型管理员", "模型中心全部权限", MODEL_PERM_CODES),
    ("org_member", "模型成员", "仅可查看模型中心", MODEL_READONLY),
]

#: downgrade 时把 model.* 加回 kb 内置角色的映射（与 0029 一致）
MODEL_PERMS_BY_KB_ROLE = {
    "owner": MODEL_PERM_CODES,
    "editor": MODEL_READONLY,
    "viewer": MODEL_READONLY,
}


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _role_id(bind, code: str):
    return bind.execute(
        sa.text("SELECT id FROM roles WHERE code = :c AND tenant_id IS NULL"),
        {"c": code},
    ).scalar()


def upgrade() -> None:
    bind = op.get_bind()

    # 1. roles 增加 scope 列（存量行默认 kb）
    if "scope" not in _columns(bind, "roles"):
        op.add_column(
            "roles",
            sa.Column("scope", sa.String(16), nullable=False, server_default="kb",
                      comment="作用域：kb / org"),
        )

    # 2. tenant_members 增加 org_role_code 列
    if "org_role_code" not in _columns(bind, "tenant_members"):
        op.add_column(
            "tenant_members",
            sa.Column("org_role_code", sa.String(64), nullable=True,
                      comment="模型（组织域）角色 code；空=回落组织角色映射"),
        )

    # 3. 内置 kb 角色标注 scope='kb'
    bind.execute(sa.text(
        "UPDATE roles SET scope = 'kb' "
        "WHERE tenant_id IS NULL AND code IN ('owner', 'editor', 'viewer')"
    ))

    # 4. 删除 owner/editor/viewer 的全部 model.* role_permissions 行
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE permission_code IN "
        "('model.read', 'model.create', 'model.update', 'model.delete') "
        "AND role_id IN ("
        "  SELECT id FROM roles WHERE tenant_id IS NULL "
        "  AND code IN ('owner', 'editor', 'viewer')"
        ")"
    ))

    # 5. 新增内置 org 角色及其 model.* 权限（幂等）
    for code, name, desc, perms in BUILTIN_ORG_ROLES:
        role_id = _role_id(bind, code)
        if role_id is None:
            bind.execute(
                sa.text(
                    "INSERT INTO roles (tenant_id, code, name, description, is_builtin, scope) "
                    "VALUES (NULL, :c, :n, :d, 1, 'org')"
                ),
                {"c": code, "n": name, "d": desc},
            )
            role_id = _role_id(bind, code)
        else:
            bind.execute(
                sa.text("UPDATE roles SET scope = 'org' WHERE id = :rid"),
                {"rid": role_id},
            )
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

    # 6. 历史自定义角色（tenant_id IS NOT NULL）直接删除重建：
    #    先清引用它们的 grants，再清 role_permissions，最后删 roles 行。
    bind.execute(sa.text(
        "DELETE FROM grants WHERE role_id IN "
        "(SELECT id FROM roles WHERE tenant_id IS NOT NULL)"
    ))
    bind.execute(sa.text(
        "DELETE FROM role_permissions WHERE role_id IN "
        "(SELECT id FROM roles WHERE tenant_id IS NOT NULL)"
    ))
    bind.execute(sa.text("DELETE FROM roles WHERE tenant_id IS NOT NULL"))


def downgrade() -> None:
    bind = op.get_bind()

    # 删内置 org 角色及其权限、引用它们的 grants
    if "scope" in _columns(bind, "roles"):
        org_ids = [
            int(r[0]) for r in bind.execute(
                sa.text("SELECT id FROM roles WHERE tenant_id IS NULL AND scope = 'org'")
            ).all()
        ]
        for rid in org_ids:
            bind.execute(
                sa.text("DELETE FROM role_permissions WHERE role_id = :rid"), {"rid": rid}
            )
            bind.execute(
                sa.text("DELETE FROM grants WHERE role_id = :rid"), {"rid": rid}
            )
            bind.execute(sa.text("DELETE FROM roles WHERE id = :rid"), {"rid": rid})

    # 把 model.* 加回 kb 内置角色（与 0029 一致）
    for role_code, perms in MODEL_PERMS_BY_KB_ROLE.items():
        role_id = _role_id(bind, role_code)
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

    # 删列，恢复 scope 拆分之前的表结构
    if "org_role_code" in _columns(bind, "tenant_members"):
        op.drop_column("tenant_members", "org_role_code")
    if "scope" in _columns(bind, "roles"):
        op.drop_column("roles", "scope")