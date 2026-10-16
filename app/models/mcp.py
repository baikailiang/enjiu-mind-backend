"""
MCP 服务器与工具注册表的 ORM 模型。

MCP 在本项目里的定位是**工具来源的一种**，落地为一张**工具注册表**：

    MCP 服务器配置 ──同步──▶ 工具注册表（tools）──▶ 工作流 / Agent 消费

工作流与 Agent 都只查注册表，不直接碰 MCP 协议 —— 服务器换了、挂了、改了，
工作流 DSL 里的引用不受影响。第一版只做 **MCP Client**（消费外部工具），
用 `source_type` 字段为后续的 builtin / http / code 三种来源预留位置。

沿用项目约定：不开 DDL 外键（见 url_source.py 的 kb_id），全部用逻辑外键 +
`tenant_id` 可空带索引做多租户隔离。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base_class import Base

# ── 取值域（与前端 types/mcp.ts、schemas/mcp.py 对齐）────────────────────────

#: 传输方式
MCP_TRANSPORT_VALUES = ("streamable_http", "sse", "stdio")

#: 鉴权方式。前三种与工作流 tool_call 节点的鉴权预置同一套语义
#: （见 workflow_engine/executors/tool_call.py 的 ---- 鉴权预设 ----）
MCP_AUTH_TYPES = ("none", "bearer", "api_key_header")

#: 连接状态（最近一次测试 / 同步的结果）
MCP_STATUS_UNKNOWN = "unknown"
MCP_STATUS_CONNECTED = "connected"
MCP_STATUS_ERROR = "error"
MCP_STATUS_VALUES = (MCP_STATUS_UNKNOWN, MCP_STATUS_CONNECTED, MCP_STATUS_ERROR)

#: 工具来源。第一版只有 mcp；其余为后续扩展预留
TOOL_SOURCE_MCP = "mcp"

#: 工具命名空间分隔符：`server_name__tool_name`，避免不同服务器同名工具冲突
MCP_TOOL_NAMESPACE_SEP = "__"


class McpServer(Base):
    """一个外部 MCP 服务器的连接配置。"""

    __tablename__ = "mcp_servers"
    __table_args__ = (
        # 同一个租户内服务器名唯一：它同时是工具命名空间前缀的来源
        UniqueConstraint("tenant_id", "name", name="uq_mcp_server_tenant_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；空表示默认租户"
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="显示名，如「生产环境 MCP」")
    transport: Mapped[str] = mapped_column(
        String(24), nullable=False, default="streamable_http", comment="传输方式：streamable_http/sse/stdio"
    )
    url: Mapped[Optional[str]] = mapped_column(
        String(500), nullable=True, comment="http/sse 地址；stdio 为空"
    )
    command: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="仅 stdio：可执行命令（仅超管可配）"
    )
    args: Mapped[Optional[str]] = mapped_column(
        Text, nullable=True, comment="仅 stdio：命令参数（JSON 数组字符串）"
    )
    headers: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", comment="附加请求头（JSON）；含鉴权 token，读取时掩码"
    )
    auth_type: Mapped[str] = mapped_column(
        String(24), nullable=False, default="none", comment="none/bearer/api_key_header"
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, comment="是否启用；停用不影响已引用工具的历史运行记录"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=MCP_STATUS_UNKNOWN, comment="最近一次测试/同步结果"
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="失败原因")
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="工具同步时间"
    )
    owner_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="创建人"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )

    def __repr__(self) -> str:
        return f"<McpServer id={self.id} name={self.name!r} transport={self.transport}>"


class RegisteredTool(Base):
    """工具注册表的一行。

    这是 MCP 的**落点**，也是后续 builtin / http / code 工具的共用底座。
    `mcp_server_id` 为逻辑外键（MCP 来源时非空）。
    """

    __tablename__ = "tools"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_tool_tenant_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment="主键")
    tenant_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="所属租户；空表示默认租户"
    )
    source_type: Mapped[str] = mapped_column(
        String(16), nullable=False, default=TOOL_SOURCE_MCP, comment="来源：mcp（预留 builtin/http/code）"
    )
    mcp_server_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, index=True, comment="来源 MCP 服务器 id（非 MCP 来源为空）"
    )
    name: Mapped[str] = mapped_column(
        String(160), nullable=False, comment="注册表内唯一名；MCP 工具为 server_name__tool_name"
    )
    original_name: Mapped[Optional[str]] = mapped_column(
        String(120), nullable=True, comment="远端原始工具名（调用时要用它）"
    )
    description: Mapped[str] = mapped_column(
        Text, nullable=False, default="", comment="从 MCP tool 声明同步"
    )
    input_schema: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", comment="JSON Schema（MCP inputSchema 原样存）；前端表单与 LLM function calling 的依据"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, comment="服务器停用/删除时置 false，而非物理删除（保护工作流引用）"
    )
    synced_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="最近一次同步时间"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False, comment="更新时间"
    )

    def __repr__(self) -> str:
        return f"<RegisteredTool id={self.id} name={self.name!r} source={self.source_type}>"
