"""
HTTP 请求节点执行器。

- URL/Header/Params/Body 均支持变量插值；
- headers / params 同时接受 `{名字: 值}` 与前端面板的 `[{key, value}]` 两种形状；
- URL 里已带的查询串与配置的 params 合并（不覆盖丢弃）；
- 内置私网地址（SSRF）防护，遵循项目 URL_ALLOW_PRIVATE_HOSTS 配置约定（只读）；
- 响应体超过 10MB 截断。
"""
import asyncio
import ipaddress
import json
import socket
from typing import Any
from urllib.parse import parse_qsl, urlparse, urlsplit, urlunsplit

import httpx

from app.core.config import settings
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_MAX_BODY_BYTES = 10 * 1024 * 1024
_DEFAULT_TIMEOUT = 30.0
_MAX_TIMEOUT = 300.0


def normalize_key_values(raw: Any) -> dict[str, str]:
    """把节点配置里的 headers / params 规整成 `{名字: 值}`。

    前端面板存的是 `[{key, value}]` 数组（见 components/workflow/panels.tsx 的
    HttpPanel / ToolPanel 与 types/workflow.ts 的 `KeyValueItem[]`），而后端早先
    只认 dict，直接 `.items()` —— 于是「加了任意一个 Header 或查询参数」的 HTTP /
    工具节点一运行就抛 `AttributeError: 'list' object has no attribute 'items'`，
    整条链路失败。这里两种形状都收：dict 原样规整（存量 DSL / 导入的 YAML 走这条），
    数组按 key/value 取，key 为空的项跳过。
    """
    if not raw:
        return {}
    items: list[tuple[Any, Any]] = []
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                items.append((item.get("key"), item.get("value")))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                items.append((item[0], item[1]))
    return {str(k): _to_text(v) for k, v in items if k}


def merge_url_params(url: str, params: dict[str, str]) -> tuple[str, dict[str, str]]:
    """把 URL 里已经写好的查询串与节点配置的 params 合并。

    httpx 的 `params=` 是**替换**整段查询串而不是追加，所以「URL 里写了
    `?fixed=1`、面板里又配了 `page=2`」时 `fixed=1` 会被静默丢掉。这里先把 URL
    自身的查询串解析出来，与配置项合并（同名以配置的为准），再把 URL 上的查询串
    摘掉，交给 httpx 统一拼。顺序保持「URL 原有的在前、配置的在后」。
    """
    if not params:
        return url, params
    parts = urlsplit(url)
    if not parts.query:
        return url, params
    existing = dict(parse_qsl(parts.query, keep_blank_values=True))
    merged = {**existing, **params}
    stripped = urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))
    return stripped, merged


class HttpExecutor(NodeExecutor):
    node_type = "http_request"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        resolved = ctx.resolve_config(
            {
                "url": ctx.get("url") or "",
                "headers": ctx.get("headers") or {},
                "params": ctx.get("params") or {},
                "body": ctx.get("body"),
            }
        )
        method = str(ctx.get("method") or "GET").upper()
        url = str(resolved.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"HTTP 节点 {ctx.node.id} 的 URL 非法：{url[:100]}")

        timeout = _clamp_timeout(ctx.get("timeout"))
        body_type = str(ctx.get("body_type") or "none")
        follow_redirects = ctx.get("follow_redirects", True) is not False

        if method in ("GET", "HEAD") and body_type != "none":
            raise ValueError(f"HTTP 节点 {ctx.node.id}：{method} 请求不支持 Body")

        headers = normalize_key_values(resolved.get("headers"))
        params = normalize_key_values(resolved.get("params"))
        request_url, params = merge_url_params(url, params)

        data: Any = None
        content: bytes | None = None
        if body_type == "json":
            data = resolved.get("body")
            headers.setdefault("Content-Type", "application/json")
        elif body_type == "form":
            body = resolved.get("body")
            data = {str(k): _to_text(v) for k, v in body.items()} if isinstance(body, dict) else _to_text(body)
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif body_type == "raw":
            content = _to_text(resolved.get("body")).encode("utf-8")

        await _guard_private_host(url)

        async with httpx.AsyncClient(timeout=timeout, follow_redirects=follow_redirects) as client:
            resp = await client.request(
                method,
                request_url,
                headers=headers,
                params=params or None,
                json=data if body_type == "json" else None,
                data=data if body_type == "form" else None,
                content=content,
            )
            raw = resp.content[:_MAX_BODY_BYTES]
            text = raw.decode(resp.encoding or "utf-8", errors="replace")
            resp_headers = {k: v for k, v in resp.headers.items()}

        # 生产语义：非 2xx 视为节点失败（可用 ignore_errors=true 关闭，把响应原样交给下游）
        if resp.status_code >= 400 and ctx.get("ignore_errors") is not True:
            raise RuntimeError(f"HTTP 接口返回 {resp.status_code}：{text[:300]}")

        parsed_json: Any = None
        content_type = resp_headers.get("content-type", "")
        if "json" in content_type.lower() or (text[:1] in ("{", "[")):
            try:
                parsed_json = json.loads(text)
            except json.JSONDecodeError:
                parsed_json = None

        outputs = {
            "status_code": resp.status_code,
            "headers": resp_headers,
            "body": text,
            "json": parsed_json if parsed_json is not None else {},
        }
        return NodeExecutionResult(
            outputs=outputs,
            metadata={
                "inputs": {
                    "method": method,
                    "url": url,
                    "headers": headers,
                    "params": params,
                    "body_type": body_type,
                    "body": resolved.get("body") if body_type != "none" else None,
                },
                "actual_url": str(resp.url),
                "response_bytes": len(resp.content),
            },
        )


async def _guard_private_host(url: str) -> None:
    """SSRF 防护：默认禁止访问私网/环回地址，URL_ALLOW_PRIVATE_HOSTS=true 时放开。"""
    if bool(getattr(settings, "URL_ALLOW_PRIVATE_HOSTS", False)):
        return
    host = urlparse(url).hostname
    if not host:
        raise ValueError(f"无法从 URL 解析主机名：{url[:100]}")
    # 字面量 IP 直接判断；域名解析后再判断所有地址
    try:
        ipaddress.ip_address(host)
        candidates = [host]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"域名解析失败：{host}（{exc}）") from exc
        candidates = [info[4][0] for info in infos]
    for ip_text in candidates:
        ip = ipaddress.ip_address(ip_text)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(
                f"禁止访问私网地址 {ip_text}（SSRF 防护）。如确需访问，请设置环境变量 URL_ALLOW_PRIVATE_HOSTS=true"
            )


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _clamp_timeout(raw: Any) -> float:
    try:
        t = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    return max(1.0, min(t, _MAX_TIMEOUT))
