"""MCP 服务器 + 工具注册表：`mcp_servers` / `tools`。

背景：引入 MCP（Model Context Protocol）作为**工具来源**。落地方式是
「MCP 服务器配置 → 同步出工具清单 → 写入工具注册表（tools）」，
工作流与 Agent 只查注册表，不直接碰 MCP 协议。

本次**纯新增两张表**，不改动任何既有表 / 数据：
- `mcp_servers`：外部 MCP 服务器的连接配置（租户内名称唯一）。
- `tools`：工具注册表，`source_type='mcp'`；用 `source_type` / `mcp_server_id`
  为后续 builtin / http / code 三种来源预留位置。

沿用项目约定：不开 DDL 外键，全用逻辑外键 + `tenant_id` 可空带索引。

Revision ID: 0035_mcp_servers_tools
Revises: 0034_wf_workflow_revision
Create Date: 2026-10-16
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0035_mcp_servers_tools"
down_revision: str = "0034_wf_workflow_revision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mcp_servers",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户；空表示默认租户"),
        sa.Column("name", sa.String(length=100), nullable=False, comment="显示名，如「生产环境 MCP」"),
        sa.Column(
            "transport", sa.String(length=24), nullable=False, server_default="streamable_http",
            comment="传输方式：streamable_http/sse/stdio",
        ),
        sa.Column("url", sa.String(length=500), nullable=True, comment="http/sse 地址；stdio 为空"),
        sa.Column("command", sa.String(length=255), nullable=True, comment="仅 stdio：可执行命令（仅超管可配）"),
        sa.Column("args", sa.Text(), nullable=True, comment="仅 stdio：命令参数（JSON 数组字符串）"),
        # ⚠️ TEXT 列**不能给 server_default**：MySQL 8（严格模式）直接报
        # "BLOB/TEXT column can't have a default value"，整个迁移会失败。
        # 这三列的默认值由 ORM 模型的 `default=` 提供（客户端默认），行为不变。
        sa.Column(
            "headers", sa.Text(), nullable=False,
            comment="附加请求头（JSON）；含鉴权 token，读取时掩码",
        ),
        sa.Column(
            "auth_type", sa.String(length=24), nullable=False, server_default="none",
            comment="none/bearer/api_key_header",
        ),
        sa.Column(
            "is_enabled", sa.Boolean(), nullable=False, server_default=sa.true(),
            comment="是否启用；停用不影响已引用工具的历史运行记录",
        ),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="unknown",
            comment="最近一次测试/同步结果：unknown/connected/error",
        ),
        sa.Column("last_error", sa.Text(), nullable=True, comment="失败原因"),
        sa.Column("last_sync_at", sa.DateTime(), nullable=True, comment="工具同步时间"),
        sa.Column("owner_id", sa.Integer(), nullable=True, comment="创建人"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_mcp_server_tenant_name"),
        comment="MCP 服务器连接配置",
    )
    op.create_index("ix_mcp_servers_tenant_id", "mcp_servers", ["tenant_id"])
    op.create_index("ix_mcp_servers_owner_id", "mcp_servers", ["owner_id"])

    op.create_table(
        "tools",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, comment="主键"),
        sa.Column("tenant_id", sa.Integer(), nullable=True, comment="所属租户；空表示默认租户"),
        sa.Column(
            "source_type", sa.String(length=16), nullable=False, server_default="mcp",
            comment="来源：mcp（预留 builtin/http/code）",
        ),
        sa.Column("mcp_server_id", sa.Integer(), nullable=True, comment="来源 MCP 服务器 id（非 MCP 来源为空）"),
        sa.Column(
            "name", sa.String(length=160), nullable=False,
            comment="注册表内唯一名；MCP 工具为 server_name__tool_name",
        ),
        sa.Column("original_name", sa.String(length=120), nullable=True, comment="远端原始工具名（调用时要用它）"),
        # description / input_schema 同为 TEXT，同样不给 server_default（同上）
        sa.Column("description", sa.Text(), nullable=False, comment="从 MCP tool 声明同步"),
        sa.Column(
            "input_schema", sa.Text(), nullable=False,
            comment="JSON Schema（MCP inputSchema 原样存）",
        ),
        sa.Column(
            "is_active", sa.Boolean(), nullable=False, server_default=sa.true(),
            comment="服务器停用/删除时置 false，而非物理删除（保护工作流引用）",
        ),
        sa.Column("synced_at", sa.DateTime(), nullable=True, comment="最近一次同步时间"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_tool_tenant_name"),
        comment="工具注册表（MCP 落点；builtin/http/code 共用底座）",
    )
    op.create_index("ix_tools_tenant_id", "tools", ["tenant_id"])
    op.create_index("ix_tools_mcp_server_id", "tools", ["mcp_server_id"])


def downgrade() -> None:
    op.drop_index("ix_tools_mcp_server_id", table_name="tools")
    op.drop_index("ix_tools_tenant_id", table_name="tools")
    op.drop_table("tools")
    op.drop_index("ix_mcp_servers_owner_id", table_name="mcp_servers")
    op.drop_index("ix_mcp_servers_tenant_id", table_name="mcp_servers")
    op.drop_table("mcp_servers")
