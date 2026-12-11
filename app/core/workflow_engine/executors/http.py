"""HTTP 共享工具：私网地址（SSRF）防护。

工作流 HTTP 节点已随工作流功能移除，这里保留被 MCP 客户端与 LLM 图片取用
复用的私网守卫，遵循项目 `URL_ALLOW_PRIVATE_HOSTS` 配置约定（只读）。
"""
import asyncio
import ipaddress
import socket
from urllib.parse import urlparse

import httpx

from app.core.config import settings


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


async def _guard_redirect_hop(request: "httpx.Request") -> None:
    """httpx 请求钩子：**每一跳**都重新做 SSRF 校验。

    只在发起前 guard 一次是不够的：`follow_redirects=True` 时重定向由 httpx
    内部跟随，不再经过业务代码 —— 公网首跳 302 到内网地址即可绕过。
    """
    await _guard_private_host(str(request.url))
