"""MaxKB 快照只读拉取。

只调用 MaxKB 的 admin 接口做三件事：
1. 可选登录（POST /admin/api/user/login，仅换取只读 token，不修改数据）；
2. GET 应用详情；
3. GET 工具详情，把自定义工具代码补进应用快照。

不包含任何 MaxKB 写接口；允许访问的主机由配置控制。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from app.core.config import settings

_APP_ID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

# 登录态缓存：同一主机 + 账号只登录一次，token 有效期内直接复用，
# 避免反复登录被 MaxKB 当成机器人（其登录失败有次数限制，会锁账号）。
# token 是只读凭据，不缓存明文密码；进程重启后首次迁移再登录一次即可。
_TOKEN_TTL_SECONDS = 6 * 60 * 60
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_TOKEN_LOCK = threading.Lock()


class MaxKBFetchError(RuntimeError):
    """给调用方看的错误（不暴露 MaxKB 内部细节以外的信息）。"""

    status: Optional[int] = None


def _token_key(base: str, username: str) -> tuple[str, str]:
    return base.lower().rstrip("/"), (username or "").strip()


def _cached_token(base: str, username: str) -> Optional[str]:
    key = _token_key(base, username)
    with _TOKEN_LOCK:
        item = _TOKEN_CACHE.get(key)
        if not item:
            return None
        token, expires_at = item
        if time.time() >= expires_at:
            _TOKEN_CACHE.pop(key, None)
            return None
        return token


def _store_token(base: str, username: str, token: str) -> None:
    key = _token_key(base, username)
    with _TOKEN_LOCK:
        _TOKEN_CACHE[key] = (token, time.time() + _TOKEN_TTL_SECONDS)


def _drop_token(base: str, username: str) -> None:
    key = _token_key(base, username)
    with _TOKEN_LOCK:
        _TOKEN_CACHE.pop(key, None)


def clear_token_cache() -> None:
    """测试/排查用：清空登录态缓存。"""
    with _TOKEN_LOCK:
        _TOKEN_CACHE.clear()


def _allowed_hosts() -> set[str]:
    return {
        host.strip().lower()
        for host in str(settings.MAXKB_READONLY_ALLOWED_HOSTS).split(",")
        if host.strip()
    }


def resolve_base_url(base_url: Optional[str]) -> str:
    base = (base_url or settings.MAXKB_READONLY_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != "https":
        raise MaxKBFetchError("MaxKB 地址必须是 https")
    hostname = (parsed.hostname or "").lower()
    if hostname not in _allowed_hosts():
        raise MaxKBFetchError(f"不允许访问该 MaxKB 主机：{hostname or base}")
    return base


def extract_app_id(app_url: str) -> str:
    match = _APP_ID_RE.search(str(app_url or ""))
    if not match:
        raise MaxKBFetchError("无法从应用链接中识别应用 ID")
    return match.group(0)


def _request(method: str, url: str, *, body: Any = None, token: Optional[str] = None) -> dict[str, Any]:
    data = None
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8", "replace")
            parsed = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        error = MaxKBFetchError(f"MaxKB 接口返回 {exc.code}：{detail[:200]}")
        error.status = int(exc.code)
        raise error from exc
    except urllib.error.URLError as exc:
        raise MaxKBFetchError(f"连接 MaxKB 失败：{exc.reason}") from exc
    if not isinstance(parsed, dict) or int(parsed.get("code") or 200) != 200:
        message = str((parsed.get("message") or parsed.get("msg") or "请求失败"))[:200] if isinstance(parsed, dict) else "MaxKB 返回格式异常"
        error = MaxKBFetchError(message)
        error.status = int(parsed.get("code") or 0) if isinstance(parsed, dict) else None
        raise error
    return parsed


def _login(base: str, username: str, password: str) -> str:
    login = _request(
        "POST", f"{base}/admin/api/user/login",
        body={"username": username, "password": password},
    )
    token = str((login.get("data") or {}).get("token") or "") if isinstance(login, dict) else ""
    if not token:
        raise MaxKBFetchError("MaxKB 登录成功但响应里没有 token")
    return token


def fetch_maxkb_snapshot(
    app_url: str,
    *,
    base_url: Optional[str] = None,
    username: Optional[str] = None,
    password: Optional[str] = None,
    token: Optional[str] = None,
) -> dict[str, Any]:
    """读取应用快照：有登录态直接复用，失效时才重新登录。只读。"""
    base = resolve_base_url(base_url)
    app_id = extract_app_id(app_url)
    username = (username or "").strip()

    if token:
        bearer = str(token).strip()
    else:
        bearer = _cached_token(base, username)
        if not bearer:
            if not username or not password:
                raise MaxKBFetchError("没有可用的 MaxKB 登录状态，请提供账号密码")
            bearer = _login(base, username, password)
            _store_token(base, username, bearer)

    def get_app(bearer_token: str) -> dict[str, Any]:
        return _request(
            "GET", f"{base}/admin/api/workspace/default/application/{app_id}",
            token=bearer_token,
        )

    try:
        snapshot = get_app(bearer)
    except MaxKBFetchError as exc:
        # token 过期/失效时重新登录一次；密码错误类的登录失败会原样抛给用户
        if getattr(exc, "status", None) in (401, 403) and username and password:
            _drop_token(base, username)
            bearer = _login(base, username, password)
            _store_token(base, username, bearer)
            snapshot = get_app(bearer)
        else:
            raise

    app = snapshot.get("data") if isinstance(snapshot.get("data"), dict) else snapshot
    if not isinstance(app, dict):
        raise MaxKBFetchError("MaxKB 应用详情格式异常")

    workflow = app.get("work_flow") or app.get("workflow") or {}
    tool_cache: dict[str, str] = {}
    for node in workflow.get("nodes") or []:
        if node.get("type") != "tool-lib-node":
            continue
        data = (node.get("properties") or {}).get("node_data")
        if not isinstance(data, dict):
            continue
        if str(data.get("code") or "").strip():
            continue
        tool_id = str(data.get("tool_lib_id") or data.get("id") or "")
        if not tool_id:
            continue
        if tool_id not in tool_cache:
            detail = _request("GET", f"{base}/admin/api/workspace/default/tool/{tool_id}", token=bearer)
            tool_data = detail.get("data") if isinstance(detail.get("data"), dict) else detail
            tool_cache[tool_id] = str((tool_data or {}).get("code") or "") if isinstance(tool_data, dict) else ""
        if tool_cache[tool_id]:
            data["code"] = tool_cache[tool_id]
    return snapshot
