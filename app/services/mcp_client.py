"""
MCP 客户端服务：连接、工具发现、同步、调用。

只做 **Client**（消费外部 MCP 工具），不做 Server。核心职责四件：

1. 连接与工具发现：`fetch_remote_tools` —— 走官方 `mcp` SDK。
2. 同步：`refresh_tools` —— 拉远端工具清单，与注册表（tools）做 diff 后写回。
3. 调用：`call_tool` —— JSON-RPC tools/call，**超时必设**。
4. 错误统一：全部抛 `McpClientError`，由端点层映射成 HTTP 状态与可读文案。

关于依赖：官方 SDK 为 async-only。本模块以 **async 函数为主**（供 async 端点
直接 await），并给 Celery / 同步上下文提供 `*_sync` 包装（内部 `asyncio.run`）。
SDK 未安装时**延迟导入**抛 `McpClientError`，不影响应用其它部分启动。
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.mcp import (
    MCP_STATUS_CONNECTED,
    MCP_STATUS_ERROR,
    MCP_TOOL_NAMESPACE_SEP,
    TOOL_SOURCE_MCP,
    McpServer,
    RegisteredTool,
)

log = logging.getLogger(__name__)

#: 调用 MCP 工具的默认超时（秒）。可被调用方覆盖。
DEFAULT_TIMEOUT_SECONDS = 30.0

#: 判定敏感请求头的关键词：命中则读取时掩码，不回显明文
_SENSITIVE_HEADER_HINTS = ("authorization", "token", "key", "secret", "cookie")

#: headers 回显用的掩码占位符。前端把掩码原样回传表示"这个值没改"。
HEADER_MASK = "••••••"


class McpClientError(Exception):
    """MCP 客户端统一异常。`code` 供上层映射（端点 → HTTP 状态；工作流 → 错误码）。"""

    def __init__(self, message: str, *, code: str = "MCP_ERROR", detail: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


# ── 配置解析（模型上的 JSON 文本 → 运行时结构）────────────────────────────────


def server_headers(server: McpServer) -> dict[str, str]:
    """解析 headers（JSON 文本）为字典；坏数据按空处理，不抛。"""
    try:
        raw = json.loads(server.headers or "{}")
    except (TypeError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


def server_args(server: McpServer) -> list[str]:
    """解析 stdio 命令参数（JSON 数组文本）为字符串列表。"""
    if not server.args:
        return []
    try:
        raw = json.loads(server.args)
    except (TypeError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [str(item) for item in raw]


def mask_headers(headers: dict[str, str]) -> dict[str, str]:
    """把敏感请求头（token 等）掩成占位符，供前端回显。绝不返回明文。"""
    masked: dict[str, str] = {}
    for key, value in headers.items():
        lowered = key.lower()
        if any(hint in lowered for hint in _SENSITIVE_HEADER_HINTS):
            masked[key] = HEADER_MASK if value else ""
        else:
            masked[key] = value
    return masked


def apply_auth(headers: dict[str, str], auth_type: str, token: Optional[str], header_name: Optional[str]) -> dict[str, str]:
    """把 bearer / api_key_header 的令牌并进 headers（与 tool_call 节点同语义）。

    返回新字典，不改入参。
    """
    merged = dict(headers)
    token = (token or "").strip()
    if auth_type != "none" and token:
        if auth_type == "bearer":
            merged["Authorization"] = f"Bearer {token}"
        elif auth_type == "api_key_header":
            merged[(header_name or "X-API-Key").strip() or "X-API-Key"] = token
    return merged


def tool_namespace(server: McpServer) -> str:
    """工具命名空间前缀 = 服务器显示名（同租户唯一）。"""
    return (server.name or "").strip()


# ── SDK 延迟加载 + SSRF 守卫 ─────────────────────────────────────────────────


def _load_client_session():
    """延迟导入官方 SDK 的 ClientSession。未安装时给出可操作提示。"""
    try:
        from mcp import ClientSession  # type: ignore
    except Exception as exc:  # pragma: no cover - 取决于部署是否装 mcp
        raise McpClientError(
            "未安装 MCP SDK（pip install mcp）。MCP 功能需要它连接外部服务器。",
            code="MCP_SDK_MISSING",
        ) from exc
    return ClientSession


async def _guard_server_url(url: str) -> None:
    """SSRF 防护：复用工作流 HTTP/工具节点同一套私有地址校验（只读复用，不改动它）。"""
    try:
        from app.core.workflow_engine.executors.http import _guard_private_host
    except Exception:  # pragma: no cover - 理论上不会发生
        return
    try:
        await _guard_private_host(url)
    except ValueError as exc:
        raise McpClientError(str(exc), code="MCP_URL_BLOCKED", detail={"url": url[:200]}) from exc


# ── 连接 ────────────────────────────────────────────────────────────────────


@dataclass
class _Connected:
    session: Any
    server_info: dict[str, Any] = field(default_factory=dict)


@asynccontextmanager
async def _connect(server: McpServer) -> AsyncIterator[_Connected]:
    """按 transport 打开一个已初始化的 MCP 会话。

    只覆盖三种传输：streamable_http / sse / stdio。连接失败统一抛 McpClientError。
    """
    ClientSession = _load_client_session()
    # 鉴权令牌在**写入时**已并进 headers（见端点层的 apply_auth），这里直接取用
    headers = server_headers(server)

    try:
        if server.transport in ("streamable_http", "sse"):
            url = (server.url or "").strip()
            if not url.startswith(("http://", "https://")):
                raise McpClientError(
                    f"服务器 {server.name} 的 URL 非法：{url[:100] or '空'}",
                    code="MCP_CONFIG_INVALID",
                )
            await _guard_server_url(url)
            if server.transport == "streamable_http":
                from mcp.client.streamable_http import streamablehttp_client  # type: ignore

                cm = streamablehttp_client(url, headers=headers or None)
            else:
                from mcp.client.sse import sse_client  # type: ignore

                cm = sse_client(url, headers=headers or None)

            async with cm as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    yield _Connected(session=session, server_info=await _safe_initialize(session))
        elif server.transport == "stdio":
            command = (server.command or "").strip()
            if not command:
                raise McpClientError("stdio 服务器未配置命令", code="MCP_CONFIG_INVALID")
            from mcp.client.stdio import StdioServerParameters, stdio_client  # type: ignore

            params = StdioServerParameters(command=command, args=server_args(server))
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    yield _Connected(session=session, server_info=await _safe_initialize(session))
        else:
            raise McpClientError(f"不支持的传输方式：{server.transport}", code="MCP_CONFIG_INVALID")
    except McpClientError:
        raise
    except Exception as exc:  # noqa: BLE001 - 第三方 SDK 异常种类多，统一收敛
        raise McpClientError(
            f"连接 MCP 服务器失败：{exc}", code="MCP_CONNECT_ERROR", detail={"server": server.name}
        ) from exc


async def _safe_initialize(session: Any) -> dict[str, Any]:
    """初始化会话并返回 serverInfo（拿不到就返回空 dict，不影响使用）。"""
    try:
        init = await session.initialize()
    except Exception:  # noqa: BLE001
        return {}
    info = getattr(init, "serverInfo", None) or getattr(init, "server_info", None)
    if info is None:
        return {}
    for attr in ("model_dump", "dict"):
        dump = getattr(info, attr, None)
        if callable(dump):
            try:
                return dict(dump())
            except Exception:  # noqa: BLE001
                break
    return {"name": str(getattr(info, "name", "") or ""), "version": str(getattr(info, "version", "") or "")}


# ── 工具发现 / 调用 ─────────────────────────────────────────────────────────


@dataclass
class RemoteTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)


async def probe_server(server: McpServer) -> tuple[dict[str, Any], list[RemoteTool]]:
    """连一次，返回 (server_info, 远端工具清单)。用于「测试连接」。"""
    async with _connect(server) as conn:
        return conn.server_info, await _list_tools(conn.session)


async def fetch_remote_tools(server: McpServer) -> list[RemoteTool]:
    async with _connect(server) as conn:
        return await _list_tools(conn.session)


async def _list_tools(session: Any) -> list[RemoteTool]:
    result = await session.list_tools()
    raw = getattr(result, "tools", None) or []
    tools: list[RemoteTool] = []
    for item in raw:
        name = str(getattr(item, "name", "") or "").strip()
        if not name:
            continue
        schema = getattr(item, "inputSchema", None)
        if schema is None:
            schema = getattr(item, "input_schema", None)
        if not isinstance(schema, dict):
            schema = {}
        tools.append(
            RemoteTool(
                name=name,
                description=str(getattr(item, "description", "") or ""),
                input_schema=schema,
            )
        )
    return tools


async def call_tool(
    server: McpServer,
    tool_name: str,
    arguments: Optional[dict[str, Any]] = None,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """调用一个 MCP 工具。tool_name 是**远端原始名**（不是命名空间名）。"""
    async with _connect(server) as conn:
        try:
            result = await asyncio.wait_for(
                conn.session.call_tool(tool_name, arguments or {}), timeout=timeout
            )
        except asyncio.TimeoutError as exc:
            raise McpClientError(
                f"MCP 工具 {tool_name} 调用超时（{timeout:g}s）",
                code="MCP_TIMEOUT",
                detail={"tool": tool_name},
            ) from exc

    content: list[dict[str, Any]] = []
    for item in (getattr(result, "content", None) or []):
        text = getattr(item, "text", None)
        if text is not None:
            content.append({"type": "text", "text": text})
        else:
            content.append({"type": str(getattr(item, "type", "unknown") or "unknown")})

    if bool(getattr(result, "isError", False)):
        raise McpClientError(
            f"MCP 工具 {tool_name} 返回错误",
            code="MCP_TOOL_ERROR",
            detail={"tool": tool_name, "content": content},
        )
    return {
        "content": content,
        "structured": getattr(result, "structuredContent", None),
    }


# ── 同步（写注册表）──────────────────────────────────────────────────────────


@dataclass
class SyncStats:
    added: int = 0
    updated: int = 0
    deactivated: int = 0
    total: int = 0


def upsert_tools(db: Session, server: McpServer, remote_tools: list[RemoteTool]) -> SyncStats:
    """把远端工具清单写进注册表（tools 表）。

    - 新增：注册表里没有 → 插入；
    - 更新：描述 / schema 变了 → 覆盖；被停用的重新拉回则复活（is_active=True）；
    - 失效：注册表里有、远端已没有 → 置 is_active=False（**不物理删除**，保护工作流引用）。
    """
    namespace = tool_namespace(server)
    now = datetime.now()
    existing = {
        row.name: row
        for row in db.scalars(
            select(RegisteredTool).where(RegisteredTool.mcp_server_id == server.id)
        )
    }
    seen: set[str] = set()
    stats = SyncStats()

    for remote in remote_tools:
        full_name = f"{namespace}{MCP_TOOL_NAMESPACE_SEP}{remote.name}"
        seen.add(full_name)
        schema_text = json.dumps(remote.input_schema, ensure_ascii=False)
        row = existing.get(full_name)
        if row is None:
            db.add(
                RegisteredTool(
                    tenant_id=server.tenant_id,
                    source_type=TOOL_SOURCE_MCP,
                    mcp_server_id=server.id,
                    name=full_name,
                    original_name=remote.name,
                    description=remote.description,
                    input_schema=schema_text,
                    is_active=True,
                    synced_at=now,
                )
            )
            stats.added += 1
        else:
            changed = (
                row.description != remote.description
                or row.input_schema != schema_text
                or row.original_name != remote.name
                or not row.is_active
            )
            row.description = remote.description
            row.input_schema = schema_text
            row.original_name = remote.name
            row.is_active = True
            row.synced_at = now
            if changed:
                stats.updated += 1
        stats.total += 1

    for name, row in existing.items():
        if name not in seen and row.is_active:
            row.is_active = False
            stats.deactivated += 1

    db.commit()
    return stats


async def refresh_tools(db: Session, server: McpServer) -> SyncStats:
    """拉远端工具清单并同步进注册表；顺带刷新服务器状态。失败置 error 后抛出。"""
    try:
        remote_tools = await fetch_remote_tools(server)
    except McpClientError as exc:
        server.status = MCP_STATUS_ERROR
        server.last_error = str(exc)
        db.commit()
        raise
    stats = upsert_tools(db, server, remote_tools)
    server.status = MCP_STATUS_CONNECTED
    server.last_error = None
    server.last_sync_at = datetime.now()
    db.commit()
    return stats


async def test_server(server: McpServer) -> tuple[dict[str, Any], list[RemoteTool]]:
    """测试连接：不写库，只探活并返回远端工具。"""
    return await probe_server(server)


# ── 同步包装（供 Celery / 同步上下文）────────────────────────────────────────


def _run_sync(coro):
    """在同步上下文里跑 async 协程。已在事件循环内调用则拒绝（避免死锁）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    raise McpClientError(
        "同步入口不能在事件循环内调用，请改用 async 版本", code="MCP_SYNC_IN_ASYNC"
    )


def guard_url_sync(url: str) -> None:
    """同步校验 URL 的 SSRF 安全性（供同步端点 / 任务在写库前调用）。"""
    _run_sync(_guard_server_url(url))


def test_server_sync(server: McpServer) -> tuple[dict[str, Any], list[RemoteTool]]:
    return _run_sync(test_server(server))


def refresh_tools_sync(db: Session, server: McpServer) -> SyncStats:
    return _run_sync(refresh_tools(db, server))
