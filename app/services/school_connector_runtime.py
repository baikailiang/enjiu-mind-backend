import ipaddress
import json
import socket
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import HTTPException

from app.core.secret_box import decrypt_secret

MAX_REPLY = 256 * 1024


def _target(url: str):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise HTTPException(400, "请输入无凭据且无锚点的 HTTPS 接入地址")
    port = parts.port or 443
    addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise HTTPException(400, "学校服务端只能连接可公开访问的 HTTPS 地址")
    address = sorted(addresses)[0]
    authority = f"[{address}]" if ":" in address else address
    url = urlunsplit((parts.scheme, f"{authority}:{port}", parts.path, parts.query, ""))
    return url, parts.netloc, parts.hostname


def _read(url: str, method: str, extra: dict, *, params=None, body=None, empty=False):
    try:
        resolved, host, server_name = _target(url)
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            with client.stream(method, resolved, params=params, json=body,
                               headers={"Host": host, **extra},
                               extensions={"sni_hostname": server_name}) as reply:
                reply.raise_for_status()
                buffer = bytearray()
                for chunk in reply.iter_bytes():
                    buffer.extend(chunk)
                    if len(buffer) > MAX_REPLY:
                        raise HTTPException(502, "连接器响应过大")
                    if "text/event-stream" in reply.headers.get("Content-Type", ""):
                        for event in buffer.replace(b"\r\n", b"\n").split(b"\n\n")[:-1]:
                            packet = b"\n".join(line[5:].strip() for line in event.splitlines() if line.startswith(b"data:"))
                            if packet:
                                message = json.loads(packet)
                                if isinstance(message, dict) and message.get("id") == body.get("id"):
                                    return message, reply.headers.get("Mcp-Session-Id")
                return (None if empty and not buffer else json.loads(buffer)), reply.headers.get("Mcp-Session-Id")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise HTTPException(502, "连接器未返回可用结果，请检查地址、凭据和接口响应") from exc


def query(config: dict, arguments: dict):
    query_key = config.get("query_parameter", "")
    q = arguments.get("query")
    if any(key != "query" for key in arguments) or (
        q is not None and (not query_key or not isinstance(q, str) or len(q) > 300)
    ):
        raise HTTPException(400, "只读连接器查询参数无效")
    headers = {"Accept": "application/json"}
    if secret := config.get("credential"):
        headers["Authorization"] = "Bearer " + decrypt_secret(secret)
    value, _ = _read(config["url"], "GET", headers, params={query_key: q} if q is not None else None)
    return value


def test_query(config: dict):
    sample = config.get("test_query", "")
    return query(config, {"query": sample} if sample else {})


def discover(url: str):
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-03-26"}
    result, session = _read(url, "POST", headers, body={
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "Steplume School", "version": "1"},
        },
    })
    if not isinstance(result, dict) or not isinstance(result.get("result"), dict):
        raise HTTPException(502, "MCP 初始化失败")
    headers["MCP-Protocol-Version"] = result["result"].get("protocolVersion", headers["MCP-Protocol-Version"])
    if session:
        headers["Mcp-Session-Id"] = session
    _read(url, "POST", headers, body={"jsonrpc": "2.0", "method": "notifications/initialized"}, empty=True)
    result, _ = _read(url, "POST", headers, body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    info = result.get("result") if isinstance(result, dict) else None
    tools = info.get("tools") if isinstance(info, dict) else None
    if not isinstance(tools, list) or not tools:
        raise HTTPException(502, "MCP 没有返回可调用工具")
    return [item["name"] for item in tools[:100] if isinstance(item, dict) and isinstance(item.get("name"), str)]
