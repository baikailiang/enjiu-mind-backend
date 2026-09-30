"""
工具节点（Tool Call）：标准 RESTful 工具调用框架。

配置：
{
    "name": "天气查询",
    "method": "GET",
    "url": "https://api.example.com/weather?city={{#start_1.city#}}",
    "auth": {"type": "bearer|api_key_header|api_key_query|none",
             "token": "{{#...#}} 或明文", "header_name": "X-API-Key", "query_name": "apikey"},
    "headers": [...], "params": [...], "body_type": "none|json|form|raw", "body": ...,
    "response_key": "data.list.0.temp",   // 可选：点路径提取响应字段作为 data
    "timeout": 30, "ignore_errors": false
}
输出：{status_code, data, body, headers}；401/403 → TOOL_AUTH_FAILED；
超时 → TOOL_TIMEOUT_ERROR；响应按 response_key 解析失败 → TOOL_RESPONSE_PARSE_ERROR。
"""
import json
from typing import Any

import httpx

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_MAX_BODY_BYTES = 10 * 1024 * 1024


class ToolCallExecutor(NodeExecutor):
    node_type = "tool_call"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        from app.core.workflow_engine.executors.http import (
            _guard_private_host,
            _guard_redirect_hop,
            _to_text,
            merge_url_params,
            normalize_key_values,
            reject_non_ascii_headers,
        )
        from app.core.workflow_engine.redaction import redact_url

        resolved = ctx.resolve_config(
            {
                "url": ctx.get("url") or "",
                "headers": ctx.get("headers") or {},
                "params": ctx.get("params") or {},
                "body": ctx.get("body"),
                "auth": ctx.get("auth") or {},
            }
        )
        method = str(ctx.get("method") or "GET").upper()
        url = str(resolved.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ClassifiedError(
                ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                f"工具 {ctx.get('name') or ctx.node.id} 的 URL 非法：{url[:100]}",
                suggestion="工具 URL 需为完整 http(s) 地址，支持变量插值。",
            )
        try:
            timeout = float(ctx.get("timeout") or 30.0)
        except (TypeError, ValueError):
            timeout = 30.0
        timeout = max(1.0, min(timeout, 300.0))
        body_type = str(ctx.get("body_type") or "none")

        # 与 HTTP 节点同一口径：前端面板存的是 [{key, value}] 数组，两种形状都收；
        # 中文头在发请求前拦下，换成人能看懂的提示（与 HTTP 节点共用同一套校验）
        headers = normalize_key_values(resolved.get("headers"))
        reject_non_ascii_headers(ctx.node.id, headers)
        params = normalize_key_values(resolved.get("params"))
        request_url, params = merge_url_params(url, params)

        # ---- 鉴权预设 ----
        auth = resolved.get("auth") or {}
        auth_type = str(auth.get("type") or "none")
        token = str(auth.get("token") or "").strip()
        if auth_type != "none":
            if not token:
                raise ClassifiedError(
                    ErrorCode.TOOL_AUTH_FAILED,
                    f"工具 {ctx.get('name') or ctx.node.id} 配置了 {auth_type} 鉴权但令牌为空",
                    suggestion="在工具配置中填写 token（支持变量引用），或把鉴权类型设为 none。",
                )
            if auth_type == "bearer":
                headers["Authorization"] = f"Bearer {token}"
            elif auth_type == "api_key_header":
                headers[str(auth.get("header_name") or "X-API-Key")] = token
            elif auth_type == "api_key_query":
                params[str(auth.get("query_name") or "apikey")] = token

        data: Any = None
        content: bytes | None = None
        if method in ("GET", "HEAD") and body_type != "none":
            raise ClassifiedError(
                ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                f"{method} 请求不支持 Body",
            )
        if body_type == "json":
            data = resolved.get("body")
            headers.setdefault("Content-Type", "application/json")
        elif body_type == "form":
            body = resolved.get("body")
            data = {str(k): _to_text(v) for k, v in body.items()} if isinstance(body, dict) else _to_text(body)
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif body_type == "raw":
            content = _to_text(resolved.get("body")).encode("utf-8")

        # SSRF 防护抛的是 ValueError；工具节点没有对应的分类分支，不包一层就会
        # 落成 INTERNAL_ERROR，用户看不到「私网被拦」这个真正原因。
        try:
            await _guard_private_host(url)
        except ValueError as exc:
            raise ClassifiedError(
                ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                str(exc),
                suggestion="确认工具地址是公网可访问的；内网工具需设置环境变量 URL_ALLOW_PRIVATE_HOSTS=true。",
                detail={"url": url[:200]},
            ) from exc
        # 同 http 节点：重定向的每一跳都要重新做 SSRF 校验（安全审计 F-004）
        client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            event_hooks={"request": [_guard_redirect_hop]},
        )
        async with client:
            try:
                resp = await client.request(
                    method, request_url, headers=headers, params=params or None,
                    json=data if body_type == "json" else None,
                    data=data if body_type == "form" else None,
                    content=content,
                )
            except httpx.TimeoutException as exc:
                raise ClassifiedError(
                    ErrorCode.TOOL_TIMEOUT_ERROR,
                    f"工具调用超时（{timeout:g}s）：{url[:120]}",
                    suggestion="增大工具节点 timeout；或给工具节点配置 max_retries 重试瞬时失败。",
                    detail={"url": url[:200]},
                ) from exc
            except httpx.HTTPError as exc:
                raise ClassifiedError(
                    ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                    f"工具调用失败：{exc}",
                    detail={"url": url[:200]},
                ) from exc

        body_text = resp.content[:_MAX_BODY_BYTES].decode(resp.encoding or "utf-8", errors="replace")
        if resp.status_code in (401, 403) and ctx.get("ignore_errors") is not True:
            raise ClassifiedError(
                ErrorCode.TOOL_AUTH_FAILED,
                f"工具鉴权失败（HTTP {resp.status_code}）：{body_text[:200]}",
                suggestion="检查鉴权类型、令牌值与 header/query 名称；令牌支持变量引用。",
                detail={"status": resp.status_code},
            )
        if resp.status_code >= 400 and ctx.get("ignore_errors") is not True:
            raise ClassifiedError(
                ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                f"工具接口返回 {resp.status_code}：{body_text[:200]}",
                suggestion="5xx 可配置 max_retries 重试；或打开 ignore_errors 拿到原始响应。",
                detail={"status": resp.status_code},
            )

        parsed: Any = None
        if "json" in (resp.headers.get("content-type") or "").lower() or body_text[:1] in ("{", "["):
            try:
                parsed = json.loads(body_text)
            except json.JSONDecodeError:
                parsed = None

        data_out: Any = parsed if parsed is not None else {}
        response_key = str(ctx.get("response_key") or "").strip()
        if response_key:
            data_out = _dig_path(data_out, response_key)
            if data_out is None:
                raise ClassifiedError(
                    ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                    f"响应中不存在路径 {response_key!r}",
                    suggestion="在调试面板查看工具原始响应（body 字段），确认 response_key 路径正确。",
                    detail={"response_key": response_key, "body_preview": body_text[:300]},
                )

        return NodeExecutionResult(
            outputs={"status_code": resp.status_code, "data": data_out, "body": body_text,
                     "headers": dict(resp.headers.items())},
            metadata={
                # 工具节点支持把令牌放进查询参数（auth_type=api_key_query），
                # 拼接后的地址会带 ?apikey=... —— 这份 metadata 会落库给同租户
                # 所有成员读，先把敏感参数掩掉（安全审计 #10）。
                "inputs": {"method": method, "url": redact_url(url), "auth_type": auth_type,
                           "body_type": body_type, "response_key": response_key or None},
                "actual_url": redact_url(str(resp.url)),
            },
        )


def _dig_path(data: Any, path: str) -> Any:
    cur = data
    for part in [p for p in path.split(".") if p]:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur
