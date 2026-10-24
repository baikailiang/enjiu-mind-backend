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
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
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


#: 上游 HTTP 状态 → 人话。连接失败时按状态码补一句，避免只抛裸的框架异常。
_HTTP_STATUS_HINTS: dict[str, str] = {
    "401": "鉴权失败：请检查令牌是否正确、是否过期",
    "403": "无权访问：令牌权限不足，或该地址不允许访问",
    "404": "地址不存在：请确认路径确实是 MCP 端点（常见为 /mcp 或 /sse）",
    "405": "方法不被允许：该地址可能不是 MCP 端点",
    "410": "上游已弃用该端点（例如 SSE 传输），请改用 streamable_http",
    "429": "被上游限流：请稍后重试",
}

_STATUS_RE = re.compile(r"\b(401|403|404|405|410|429)\b")


def _root_cause(exc: BaseException, depth: int = 0) -> BaseException:
    """取出被 ExceptionGroup 包住的最内层异常。

    anyio 的 TaskGroup 会把真实原因塞进 `exceptions`，直接 str() 只能看到
    「unhandled errors in a TaskGroup (1 sub-exception)」，对排查毫无帮助。
    """
    children = getattr(exc, "exceptions", None)
    if depth >= 8 or not children:
        return exc
    return _root_cause(children[0], depth + 1)


def _describe_connect_error(exc: BaseException) -> str:
    """把连接异常转成一句可操作的话（能识别上游 HTTP 状态就给针对性提示）。"""
    root = _root_cause(exc)
    text = str(root).strip() or root.__class__.__name__
    match = _STATUS_RE.search(text)
    if match:
        hint = _HTTP_STATUS_HINTS.get(match.group(1))
        if hint:
            return f"{hint}（上游原文：{text[:160]}）"
    return text[:300]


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
            f"连接 MCP 服务器失败：{_describe_connect_error(exc)}",
            code="MCP_CONNECT_ERROR",
            detail={"server": server.name},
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


#: 单个非文本内容块（图片 base64 / 二进制 resource）保留的最大字符数。再大就只留
#: 元信息 + 截断标记 —— 目的是"不静默丢内容"，不是把几百 MB 的 base64 塞进运行详情。
MAX_INLINE_BLOCK_CHARS = 200_000


def _content_block(item: Any) -> dict[str, Any]:
    """把一个 MCP 内容块转成可序列化的字典，**保留类型与元信息**。

    旧实现只认 `text`：图片块退化成 `{"type": "image"}`，resource 块连 URI 都没有，
    于是节点"成功"却拿到空正文（缺陷 DEF-05）。这里按块类型保留
    `text` / `data`（base64） / `mimeType` / `uri` / `name` / 内层 `resource`，
    体积超限时截断并标记 `truncated`。
    """
    kind = str(getattr(item, "type", "unknown") or "unknown")
    block: dict[str, Any] = {"type": kind}

    text = getattr(item, "text", None)
    if isinstance(text, str):
        block["text"] = text

    mime = getattr(item, "mimeType", None) or getattr(item, "mime_type", None)
    if mime:
        block["mimeType"] = str(mime)

    data = getattr(item, "data", None)
    if isinstance(data, str):
        if len(data) > MAX_INLINE_BLOCK_CHARS:
            block["data"] = data[:MAX_INLINE_BLOCK_CHARS]
            block["truncated"] = True
            block["data_chars"] = len(data)
        else:
            block["data"] = data

    for attr, key in (("uri", "uri"), ("name", "name"), ("description", "description")):
        value = getattr(item, attr, None)
        if isinstance(value, str) and value:
            block[key] = value

    # EmbeddedResource：真正的 uri / mimeType / 正文都挂在 .resource 上
    resource = getattr(item, "resource", None)
    if resource is not None:
        inner: dict[str, Any] = {}
        for attr in ("uri", "mimeType", "mime_type", "text", "blob"):
            value = getattr(resource, attr, None)
            if isinstance(value, str) and value:
                if attr == "blob" and len(value) > MAX_INLINE_BLOCK_CHARS:
                    inner["blob"] = value[:MAX_INLINE_BLOCK_CHARS]
                    inner["truncated"] = True
                    inner["blob_chars"] = len(value)
                else:
                    inner[attr] = value
        if inner:
            block["resource"] = inner
    return block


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

    content: list[dict[str, Any]] = [
        _content_block(item) for item in (getattr(result, "content", None) or [])
    ]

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

    存量行按 `(tenant_id, name)` 取、而不是按 `mcp_server_id`：唯一键就是前者，而删除服务器
    只把工具软失效、不删行。同名服务器重建后 `server.id` 变了，旧行就成了「孤儿行」——
    按 id 查会漏掉它们，随后 INSERT 会撞唯一键（Duplicate entry）。这里按名字取回，
    命中孤儿行就改绑到新服务器，等价于设计文档说的「重新添加同名服务器即可复活」。
    """
    namespace = tool_namespace(server)
    now = datetime.now()
    # 命名空间 = 服务器名（同租户唯一），因此按 name 索引不会误伤其它服务器的工具
    existing = {
        row.name: row
        for row in db.scalars(
            select(RegisteredTool).where(
                RegisteredTool.tenant_id == server.tenant_id,
                RegisteredTool.source_type == TOOL_SOURCE_MCP,
            )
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
            # 孤儿行（原服务器已删除）：改绑到新服务器，等同「复活」
            rebound = row.mcp_server_id != server.id
            row.mcp_server_id = server.id
            changed = (
                rebound
                or row.description != remote.description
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
        # 只失效**本服务器**的工具；其它服务器的同名空间行不归这里管
        if name not in seen and row.mcp_server_id == server.id and row.is_active:
            row.is_active = False
            stats.deactivated += 1

    try:
        db.commit()
    except IntegrityError as exc:
        # 唯一键仍然冲突（例如并发同步）：给出可读文案，别让 SQL 明文冒到前端
        db.rollback()
        raise McpClientError(
            f"工具同步失败：注册表存在同名工具冲突（服务器 {server.name}），请重试",
            code="MCP_TOOL_SYNC_CONFLICT",
            detail={"server": server.name},
        ) from exc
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
