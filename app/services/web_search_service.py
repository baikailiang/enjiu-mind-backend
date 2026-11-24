"""任务智能体的网页搜索与网页正文读取。

- 搜索厂商 Key 只保存在后端，任务引擎通过工具网关回调，不把 Key 下发到租户引擎；
- 网页读取做 SSRF 防护：只允许 http/https，拒绝内网/回环/链路本地/云元数据地址，
  重定向逐跳校验，限制响应大小和超时。
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import httpx

from app.core.config import settings

log = logging.getLogger(__name__)

# 测试可替换为 MockTransport；生产保持 None
_TRANSPORT: httpx.AsyncBaseTransport | None = None

_SEARCH_CACHE: dict[tuple[str, str, int], tuple[float, dict[str, Any]]] = {}
_MAX_REDIRECTS = 3


class WebFetchError(RuntimeError):
    pass


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._title_parts: list[str] = []
        self._in_title = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        lowered = tag.lower()
        if lowered in ("script", "style", "noscript", "svg"):
            self._skip_depth += 1
        elif lowered == "title":
            self._in_title = True
        elif lowered in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in ("script", "style", "noscript", "svg"):
            self._skip_depth = max(0, self._skip_depth - 1)
        elif lowered == "title":
            self._in_title = False
        elif lowered in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
        self.parts.append(data)

    @property
    def title(self) -> str:
        return " ".join("".join(self._title_parts).split())

    @property
    def text(self) -> str:
        raw = "".join(self.parts)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _provider() -> str:
    return str(settings.AGENT_WEB_SEARCH_PROVIDER or "").strip().lower()


def _api_key() -> str:
    return str(settings.AGENT_WEB_SEARCH_API_KEY or "").strip()


def _search_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=_TRANSPORT,
        timeout=httpx.Timeout(timeout),
        trust_env=False,
        follow_redirects=True,
    )


async def search_web(query: str, *, top_k: int = 5) -> dict[str, Any]:
    """调用已配置的搜索厂商；未配置或失败时返回结构化错误，不抛到端点外。"""
    text = str(query or "").strip()
    limit = max(1, min(10, int(top_k or 5)))
    if not text:
        return {"hits": [], "count": 0, "error": "搜索关键词不能为空"}

    provider = _provider()
    if not provider:
        return {
            "hits": [],
            "count": 0,
            "error": "网页搜索未配置：请设置 AGENT_WEB_SEARCH_PROVIDER 与 API Key",
        }
    key = _api_key()
    if not key:
        return {
            "hits": [],
            "count": 0,
            "provider": provider,
            "error": "网页搜索缺少 API Key",
        }

    cache_key = (provider, text, limit)
    ttl = max(0, int(settings.AGENT_WEB_SEARCH_CACHE_TTL_SECONDS or 0))
    if ttl > 0:
        cached = _SEARCH_CACHE.get(cache_key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

    timeout = max(1.0, float(settings.AGENT_WEB_SEARCH_TIMEOUT_SECONDS or 15))
    try:
        async with _search_client(timeout) as client:
            if provider == "tavily":
                result = await _search_tavily(client, text, limit, key)
            elif provider == "serper":
                result = await _search_serper(client, text, limit, key)
            else:
                return {
                    "hits": [],
                    "count": 0,
                    "provider": provider,
                    "error": f"不支持的搜索厂商：{provider}",
                }
    except Exception as exc:  # noqa: BLE001 - 搜索失败以结构化错误回给模型
        log.warning("网页搜索失败：provider=%s", provider, exc_info=True)
        return {
            "hits": [],
            "count": 0,
            "provider": provider,
            "error": f"搜索失败：{type(exc).__name__}: {exc}",
        }

    result["provider"] = provider
    result["count"] = len(result.get("hits") or [])
    if ttl > 0:
        _SEARCH_CACHE[cache_key] = (time.monotonic() + ttl, result)
        if len(_SEARCH_CACHE) > 512:
            now = time.monotonic()
            for key_item in [k for k, v in _SEARCH_CACHE.items() if v[0] <= now]:
                _SEARCH_CACHE.pop(key_item, None)
    return result


async def _search_tavily(
    client: httpx.AsyncClient, query: str, top_k: int, key: str
) -> dict[str, Any]:
    endpoint = (
        str(settings.AGENT_WEB_SEARCH_ENDPOINT or "").strip()
        or "https://api.tavily.com/search"
    )
    response = await client.post(
        endpoint,
        json={
            "api_key": key,
            "query": query,
            "max_results": top_k,
            "search_depth": "basic",
            "include_answer": False,
        },
    )
    response.raise_for_status()
    data = response.json()
    hits = []
    for item in (data.get("results") or [])[:top_k]:
        if not isinstance(item, dict):
            continue
        hits.append(
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "snippet": str(item.get("content") or item.get("snippet") or "")[:1200],
                "score": item.get("score"),
                "source": "tavily",
            }
        )
    return {"hits": hits}


async def _search_serper(
    client: httpx.AsyncClient, query: str, top_k: int, key: str
) -> dict[str, Any]:
    endpoint = (
        str(settings.AGENT_WEB_SEARCH_ENDPOINT or "").strip()
        or "https://google.serper.dev/search"
    )
    response = await client.post(
        endpoint,
        headers={"X-API-KEY": key, "Content-Type": "application/json"},
        json={"q": query, "num": top_k},
    )
    response.raise_for_status()
    data = response.json()
    hits = []
    for item in (data.get("organic") or [])[:top_k]:
        if not isinstance(item, dict):
            continue
        hits.append(
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("link") or ""),
                "snippet": str(item.get("snippet") or "")[:1200],
                "score": None,
                "source": "serper",
            }
        )
    return {"hits": hits}


def _check_host(host: str) -> None:
    if not host:
        raise WebFetchError("URL 缺少主机名")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise WebFetchError(f"域名解析失败：{host}") from exc
    addresses = {info[4][0].split("%", 1)[0] for info in infos}
    if not addresses:
        raise WebFetchError(f"域名解析失败：{host}")
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError as exc:
            raise WebFetchError(f"无法识别的地址：{raw}") from exc
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise WebFetchError("不允许访问内网、回环或保留地址")


def _validate_url(url: str) -> str:
    value = str(url or "").strip()
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https"):
        raise WebFetchError("只允许 http/https 地址")
    if parsed.username or parsed.password:
        raise WebFetchError("URL 不能包含账号密码")
    if not parsed.hostname:
        raise WebFetchError("URL 缺少主机名")
    if not bool(settings.AGENT_WEB_FETCH_ALLOW_PRIVATE_HOSTS):
        _check_host(parsed.hostname)
    return value


def _extract_text(body: str, content_type: str) -> tuple[str, str]:
    if "html" not in content_type.lower() and "<html" not in body[:500].lower():
        return "", body
    parser = _TextExtractor()
    parser.feed(body)
    parser.close()
    return parser.title, parser.text


async def _validate_url_async(url: str) -> str:
    # DNS 解析可能阻塞，放到线程池，别卡住事件循环
    return await asyncio.to_thread(_validate_url, url)


async def fetch_web_page(url: str, *, max_chars: int = 4000) -> dict[str, Any]:
    """读取网页正文；返回结构化结果，失败时抛 WebFetchError。"""
    current = await _validate_url_async(url)
    limit_chars = max(200, min(20000, int(max_chars or 4000)))
    max_bytes = max(1024, int(settings.AGENT_WEB_FETCH_MAX_BYTES or 2 * 1024 * 1024))
    timeout = max(1.0, float(settings.AGENT_WEB_FETCH_TIMEOUT_SECONDS or 15))

    async with httpx.AsyncClient(
        transport=_TRANSPORT,
        timeout=httpx.Timeout(timeout),
        trust_env=False,
        follow_redirects=False,
    ) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            async with client.stream(
                "GET",
                current,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (compatible; EnjiuMindTaskBot/1.0; +https://enjiu.local)"
                    )
                },
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise WebFetchError("重定向缺少 Location")
                    current = await _validate_url_async(
                        urljoin(current, location)
                    )
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if content_type and not any(
                    token in content_type.lower()
                    for token in ("text/", "json", "xml", "javascript")
                ):
                    raise WebFetchError(f"不支持的内容类型：{content_type[:80]}")
                encoding = response.encoding or "utf-8"
                chunks: list[bytes] = []
                total = 0
                truncated = False
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        truncated = True
                        break
                    chunks.append(chunk)
                body = b"".join(chunks).decode(encoding, errors="replace")
                title, text = _extract_text(body, content_type)
                normalized = "\n".join(
                    line.strip() for line in text.splitlines() if line.strip()
                )
                if not normalized:
                    normalized = body
                clipped = normalized[:limit_chars]
                return {
                    "url": current,
                    "status": response.status_code,
                    "content_type": content_type,
                    "title": title,
                    "text": clipped,
                    "truncated": truncated or len(normalized) > limit_chars,
                }
    raise WebFetchError("重定向次数过多")
