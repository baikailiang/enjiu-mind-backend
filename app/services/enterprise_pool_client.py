"""企业端公共能力池服务客户端（配置驱动，仅学校后端调用）。"""
from __future__ import annotations

import ipaddress
import json
import logging
from typing import Any

import httpx
from fastapi import HTTPException

from app.core.config import settings

API_PREFIX = "/api"
log = logging.getLogger(__name__)
_connected_reported = False


def _is_loopback(hostname: str) -> bool:
    name = hostname.strip().lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def configured() -> bool:
    return bool(
        settings.ENTERPRISE_API_BASE_URL.strip()
        and settings.ENTERPRISE_TENANT_CODE.strip()
        and settings.ENTERPRISE_TENANT_SECRET.strip()
    )


def _base_url() -> str:
    raw = settings.ENTERPRISE_API_BASE_URL.strip().rstrip("/")
    if not raw:
        raise HTTPException(503, "尚未配置企业端公共池接口")
    try:
        url = httpx.URL(raw)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(503, "企业端公共池地址配置无效") from exc
    if not url.host:
        raise HTTPException(503, "企业端公共池地址配置无效")
    if url.scheme == "https":
        return raw
    if url.scheme == "http" and (
        _is_loopback(str(url.host)) or settings.ENTERPRISE_ALLOW_INSECURE_HTTP
    ):
        return raw
    raise HTTPException(503, "企业端公共池地址必须使用 HTTPS")


def _headers() -> dict[str, str]:
    code = settings.ENTERPRISE_TENANT_CODE.strip()
    secret = settings.ENTERPRISE_TENANT_SECRET.strip()
    if not code or not secret:
        raise HTTPException(503, "尚未配置企业端公共池凭证")
    return {
        "Authorization": f"Bearer {secret}",
        "X-Enterprise-Tenant": code,
        "Accept": "application/json",
    }


def _timeout() -> httpx.Timeout:
    value = float(settings.ENTERPRISE_HTTP_TIMEOUT_SECONDS or 10.0)
    return httpx.Timeout(max(1.0, min(value, 120.0)))


def _error_detail(response: httpx.Response, fallback: str) -> str:
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        body = None
    if isinstance(body, dict):
        for key in ("error", "detail", "message"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:300]
    return fallback


def report_connected(*, client_version: str = "", force: bool = False) -> bool:
    """向企业端上报学校服务接入成功回执。失败返回 False，不阻断主流程。"""
    global _connected_reported
    if not force and _connected_reported:
        return True
    if not configured():
        return False
    try:
        base = _base_url() + API_PREFIX
        headers = _headers()
        with httpx.Client(timeout=_timeout(), follow_redirects=False, trust_env=False) as client:
            response = client.post(
                base + "/ingest/connect-receipt",
                headers=headers,
                json={
                    "source": "school-backend",
                    "clientVersion": (client_version or "")[:64],
                },
            )
        if response.status_code == 200:
            _connected_reported = True
            return True
        log.warning(
            "企业端接入回执上报失败：HTTP %s %s",
            response.status_code,
            _error_detail(response, "")[:120],
        )
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("企业端接入回执上报失败：%s", exc)
        return False


def list_models(since: int = 0, *, timeout: float | None = None) -> dict[str, Any]:
    """拉取当前学校租户已授权的企业模型配置与租约信息。"""
    base = _base_url() + API_PREFIX
    headers = _headers()
    request_timeout = httpx.Timeout(timeout if timeout is not None else _timeout())
    try:
        with httpx.Client(timeout=request_timeout, follow_redirects=False, trust_env=False) as client:
            response = client.get(
                base + "/enterprise-market/models",
                params={"since": int(since)},
                headers=headers,
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "企业端模型同步请求超时") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "企业端模型同步服务暂不可用") from exc
    if response.status_code != 200:
        status = response.status_code if 400 <= response.status_code < 500 else 502
        raise HTTPException(status, _error_detail(response, "同步企业模型失败"))
    try:
        data = response.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, "企业端模型同步返回格式无效") from exc
    if not isinstance(data, dict):
        raise HTTPException(502, "企业端模型同步返回格式无效")
    return data


def upload_capability(
    *,
    kind: str,
    name: str,
    description: str,
    category: str,
    tags: list[str],
    version: str,
    origin_slug: str,
    metadata: dict[str, Any],
    package: bytes,
) -> dict[str, Any]:
    base = _base_url() + API_PREFIX
    headers = _headers()
    extension = ".tar.gz" if kind == "expert" else ".zip"
    try:
        with httpx.Client(timeout=_timeout(), follow_redirects=False, trust_env=False) as client:
            response = client.post(
                base + "/ingest/capabilities",
                headers=headers,
                data={
                    "kind": kind,
                    "name": name,
                    "description": description,
                    "category": category,
                    "tags": json.dumps(tags, ensure_ascii=False),
                    "version": version,
                    "originSlug": origin_slug,
                    "metadata": json.dumps(metadata, ensure_ascii=False),
                },
                files={"file": (f"{kind}-{version}{extension}", package, "application/octet-stream")},
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "企业端公共池请求超时，请稍后重试") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "企业端公共池服务暂不可用，请稍后重试") from exc
    if response.status_code not in (200, 201):
        detail = _error_detail(response, "企业端公共池上传失败，请稍后重试")
        status = response.status_code if 400 <= response.status_code < 500 else 502
        raise HTTPException(status, detail)
    try:
        return response.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, "企业端公共池返回格式无效") from exc


def list_pool_items(kind: str) -> list[dict[str, Any]]:
    base = _base_url() + API_PREFIX
    try:
        with httpx.Client(timeout=_timeout(), follow_redirects=False, trust_env=False) as client:
            response = client.get(
                base + "/enterprise-market/items",
                params={"kind": kind},
                headers=_headers(),
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "企业端公共池请求超时") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "企业端公共池服务暂不可用") from exc
    if response.status_code != 200:
        status = response.status_code if 400 <= response.status_code < 500 else 502
        raise HTTPException(status, _error_detail(response, "读取企业端公共池失败"))
    try:
        data = response.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, "企业端公共池返回格式无效") from exc
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise HTTPException(502, "企业端公共池返回格式无效")
    return [item for item in items if isinstance(item, dict)]


def get_pool_item(pool_id: str) -> dict[str, Any]:
    base = _base_url() + API_PREFIX
    try:
        with httpx.Client(timeout=_timeout(), follow_redirects=False, trust_env=False) as client:
            response = client.get(
                base + f"/enterprise-market/items/{pool_id}",
                headers=_headers(),
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "企业端公共池请求超时") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "企业端公共池服务暂不可用") from exc
    if response.status_code != 200:
        status = response.status_code if 400 <= response.status_code < 500 else 502
        raise HTTPException(status, _error_detail(response, "读取企业端公共池详情失败"))
    try:
        data = response.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, "企业端公共池返回格式无效") from exc
    item = data.get("item") if isinstance(data, dict) else None
    if not isinstance(item, dict):
        raise HTTPException(502, "企业端公共池返回格式无效")
    return item


def download_pool_package(pool_id: str, version: str) -> bytes:
    base = _base_url() + API_PREFIX
    try:
        with httpx.Client(timeout=_timeout(), follow_redirects=False, trust_env=False) as client:
            response = client.get(
                base + f"/enterprise-market/bundles/{pool_id}/download",
                params={"version": version},
                headers=_headers(),
            )
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "企业端公共池请求超时") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "企业端公共池服务暂不可用") from exc
    if response.status_code != 200:
        status = response.status_code if 400 <= response.status_code < 500 else 502
        raise HTTPException(status, _error_detail(response, "下载企业端公共池能力包失败"))
    return response.content
