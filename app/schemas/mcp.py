"""
MCP 服务器与工具的 Pydantic Schema。

取值域与模型（app/models/mcp.py）+ 前端（types/mcp.ts）三处对齐。
"""
from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

McpTransport = Literal["streamable_http", "sse", "stdio"]
McpAuthType = Literal["none", "bearer", "api_key_header"]


def _strip_required(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("不能为空")
    return stripped


class McpServerCreate(BaseModel):
    """新增 MCP 服务器请求。"""

    name: str = Field(..., min_length=1, max_length=100, description="显示名，租户内唯一")
    transport: McpTransport = Field(default="streamable_http", description="传输方式")
    url: Optional[str] = Field(default=None, max_length=500, description="http/sse 地址；stdio 留空")
    command: Optional[str] = Field(default=None, max_length=255, description="仅 stdio：命令（仅超管）")
    args: Optional[list[str]] = Field(default=None, description="仅 stdio：命令参数")
    headers: Optional[dict[str, str]] = Field(default=None, description="附加请求头")
    auth_type: McpAuthType = Field(default="none", description="鉴权方式")
    token: Optional[str] = Field(
        default=None, max_length=2048, description="便捷字段：bearer/api_key_header 的令牌，服务端并进 headers"
    )
    header_name: Optional[str] = Field(
        default=None, max_length=64, description="api_key_header 时的 Header 名（默认 X-API-Key）"
    )
    is_enabled: bool = Field(default=True, description="是否启用")

    _strip_name = field_validator("name")(_strip_required)


class McpServerUpdate(BaseModel):
    """编辑 MCP 服务器请求。字段缺省表示不改动。

    `token` 不传表示不动既有令牌（前端拿不到明文，只回显掩码）。
    """

    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    transport: Optional[McpTransport] = None
    url: Optional[str] = Field(default=None, max_length=500)
    command: Optional[str] = Field(default=None, max_length=255)
    args: Optional[list[str]] = None
    headers: Optional[dict[str, str]] = None
    auth_type: Optional[McpAuthType] = None
    token: Optional[str] = Field(default=None, max_length=2048)
    header_name: Optional[str] = Field(default=None, max_length=64)
    is_enabled: Optional[bool] = None


class McpServerOut(BaseModel):
    """服务器响应体。headers 是**掩码后**的字典，绝不回显明文令牌。"""

    id: int
    name: str
    transport: str
    url: Optional[str] = None
    command: Optional[str] = None
    args: list[str] = Field(default_factory=list)
    headers: dict[str, str] = Field(default_factory=dict)
    auth_type: str
    is_enabled: bool
    status: str
    last_error: Optional[str] = None
    last_sync_at: Optional[datetime] = None
    tool_count: int = 0
    created_at: datetime
    updated_at: datetime


class McpServerListResponse(BaseModel):
    items: list[McpServerOut]
    total: int


class McpToolOut(BaseModel):
    id: int
    server_id: Optional[int] = None
    name: str
    original_name: Optional[str] = None
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)
    is_active: bool
    synced_at: Optional[datetime] = None


class McpToolListResponse(BaseModel):
    items: list[McpToolOut]
    total: int


class McpTestResult(BaseModel):
    """测试连接结果。ret 字段名保持直白，便于前端提示。"""

    ok: bool
    message: str
    server_info: dict[str, Any] = Field(default_factory=dict)
    tool_count: int = 0
    tool_names: list[str] = Field(default_factory=list)


class McpRefreshResult(BaseModel):
    added: int = 0
    updated: int = 0
    deactivated: int = 0
    total: int = 0
    message: str = ""
