"""技能包（Skill Packs）：`skill_packs` / `skill_pack_files` / `skill_pack_imports`。

背景：引入 **Agent Skills 开放标准**（agentskills.io）的能力包。技能包 =
一个目录（`SKILL.md` + 可选 `scripts/ references/ assets/`），**文件为正本**
（存对象存储，本项目生产是 MinIO），数据库只存元数据 + 存储指针。

本次**纯新增三张表**，不改动任何既有表 / 数据：
- `skill_packs`：主表（元数据 + 存储前缀 + 开关状态）
- `skill_pack_files`：包内文件清单 + 安全扫描结果
- `skill_pack_imports`：导入审计（zip / git / market / authored）

沿用项目约定：不开 DDL 外键（逻辑外键）+ `tenant_id` 可空带索引。
⚠️ **TEXT 列一律不写 server_default**（MySQL 8 严格模式会拒绝，见 0035 的教训）。

Revision ID: 0036_skill_packs
Revises: 0035_mcp_servers_tools
Create Date: 2026-10-16
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0036_skill_packs"
down_revision: str = "0035_mcp_servers_tools"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "skill_packs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户；空表示默认租户"),
        sa.Column(
            "name", sa.String(length=64), nullable=False,
            comment="技能包名（= SKILL.md 的 name = 包目录名，同租户唯一）",
        ),
        sa.Column("display_name", sa.String(length=100), nullable=False, server_default="", comment="界面显示名"),
        # description / metadata_json / allowed_tools 是 TEXT：不能给 server_default
        sa.Column("description", sa.Text(), nullable=False, comment="取自 SKILL.md 的 description"),
        sa.Column("version", sa.String(length=32), nullable=False, server_default="1.0.0", comment="版本号（平台补充）"),
        sa.Column(
            "source_type", sa.String(length=16), nullable=False, server_default="zip",
            comment="builtin/zip/git/market/authored",
        ),
        sa.Column("source_url", sa.String(length=500), nullable=True, comment="git 地址或市场来源"),
        sa.Column("storage_prefix", sa.String(length=500), nullable=True, comment="对象存储 key 前缀"),
        sa.Column("license", sa.String(length=500), nullable=True, comment="SKILL.md 的 license"),
        sa.Column("compatibility", sa.String(length=500), nullable=True, comment="SKILL.md 的 compatibility"),
        sa.Column("metadata_json", sa.Text(), nullable=False, comment="frontmatter metadata（原样 JSON）"),
        sa.Column("allowed_tools", sa.Text(), nullable=False, comment="allowed-tools 原样"),
        sa.Column(
            "scripts_enabled", sa.Boolean(), nullable=False, server_default=sa.false(),
            comment="脚本开关：默认关，管理员按技能逐个开",
        ),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="pending",
            comment="pending（待启用）/enabled/disabled",
        ),
        sa.Column("script_count", sa.Integer(), nullable=False, server_default="0", comment="包内脚本数"),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0", comment="包内文件数"),
        sa.Column("owner_id", sa.Integer(), nullable=True, comment="导入人 / 创建人"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_skill_pack_tenant_name"),
        comment="技能包（Agent Skills 包；文件本体在对象存储）",
    )
    op.create_index("ix_skill_packs_tenant_id", "skill_packs", ["tenant_id"])
    op.create_index("ix_skill_packs_owner_id", "skill_packs", ["owner_id"])

    op.create_table(
        "skill_pack_files",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("pack_id", sa.Integer(), nullable=False, comment="所属技能包"),
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户"),
        sa.Column("path", sa.String(length=500), nullable=False, comment="包内相对路径"),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0", comment="字节数"),
        sa.Column(
            "kind", sa.String(length=16), nullable=False, server_default="other",
            comment="skill_md/script/reference/asset/other",
        ),
        sa.Column("risk_flags", sa.Text(), nullable=False, comment="扫描风险标记（JSON 数组）"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        comment="技能包内文件清单 + 扫描结果",
    )
    op.create_index("ix_skill_pack_files_pack_id", "skill_pack_files", ["pack_id"])
    op.create_index("ix_skill_pack_files_tenant_id", "skill_pack_files", ["tenant_id"])

    op.create_table(
        "skill_pack_imports",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("pack_id", sa.Integer(), nullable=True, comment="成功时对应技能包；失败为空"),
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户"),
        sa.Column(
            "source_type", sa.String(length=16), nullable=False, server_default="zip",
            comment="zip/git/market/authored",
        ),
        sa.Column("source_ref", sa.String(length=500), nullable=True, comment="来源地址"),
        sa.Column("operator_id", sa.Integer(), nullable=True, comment="操作人"),
        sa.Column(
            "result", sa.String(length=16), nullable=False, server_default="ok",
            comment="ok/rejected/failed",
        ),
        sa.Column("message", sa.Text(), nullable=False, comment="校验/扫描/失败说明"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        comment="技能包导入审计",
    )
    op.create_index("ix_skill_pack_imports_pack_id", "skill_pack_imports", ["pack_id"])
    op.create_index("ix_skill_pack_imports_tenant_id", "skill_pack_imports", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_skill_pack_imports_tenant_id", table_name="skill_pack_imports")
    op.drop_index("ix_skill_pack_imports_pack_id", table_name="skill_pack_imports")
    op.drop_table("skill_pack_imports")
    op.drop_index("ix_skill_pack_files_tenant_id", table_name="skill_pack_files")
    op.drop_index("ix_skill_pack_files_pack_id", table_name="skill_pack_files")
    op.drop_table("skill_pack_files")
    op.drop_index("ix_skill_packs_owner_id", table_name="skill_packs")
    op.drop_index("ix_skill_packs_tenant_id", table_name="skill_packs")
    op.drop_table("skill_packs")
