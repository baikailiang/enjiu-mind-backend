"""连接器 OAuth broker：后端代办授权、刷新与撤销，桌面只拿短期 access token。

安全约定（与需求一一对应）：
- client secret **不在连接器包内**：从环境变量 `CONNECTOR_OAUTH_CLIENTS` 读取，
  格式 `{"<slug>": {"clientSecret": "..."}}`；没配就明确 400，不回退到包内。
- state 只存 sha256，PKCE verifier 加密落库，5 分钟过期、单次使用。
- access / refresh token 一律 `encrypt_secret` 后落库；attempt 完成后仅保留
  10 分钟供桌面轮询一次，之后清掉密文。
- 所有上游 HTTP：30 秒超时、禁止跟随重定向、HTTPS（本机回环允许 HTTP 仅
  用于本地联调/测试）、响应体上限 1 MiB、JSON 解析失败明确报错。
- 刷新遇到 invalid_grant 立即清空本地 token 并置 `reauthorize`；撤销即使上游
  失败也先删本地绑定，绝不留下可用 token。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.secret_box import SecretDecryptError, decrypt_secret, encrypt_secret
from app.models.connector_market import (
    ATTEMPT_STATUS_CANCELLED,
    ATTEMPT_STATUS_COMPLETED,
    ATTEMPT_STATUS_EXPIRED,
    ATTEMPT_STATUS_FAILED,
    ATTEMPT_STATUS_PENDING,
    BINDING_STATUS_CONNECTED,
    BINDING_STATUS_REAUTHORIZE,
    ConnectorOAuthAttempt,
    ConnectorOAuthBinding,
)
from app.models.user import User
from app.services import connector_market_service as market
from app.services import permission_service
from app.models.school_market import SchoolMarketRelease
from app.services.school_market_access import require_if_managed
from app.services.connector_market_service import (
    AUTH_TYPE_OAUTH,
    ConnectorMarketError,
    is_loopback,
)
from app.services.permission_service import PermissionContext

#: 授权事务（state + verifier）有效期
ATTEMPT_TTL = timedelta(minutes=5)
#: attempt 完成后 access token 可被轮询读取的时间窗
ATTEMPT_TOKEN_WINDOW = timedelta(minutes=10)
#: 上游 OAuth 请求超时（秒）
HTTP_TIMEOUT = 30.0
#: 上游 OAuth 响应体上限
MAX_HTTP_RESPONSE = 1024 * 1024

_SCOPE_SPLIT_RE = re.compile(r"[\s,]+")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fail(code: str, message: str, status: int = 400) -> None:
    raise ConnectorMarketError(code, message, status)


def _json_list(raw: Optional[str]) -> list[str]:
    try:
        value = json.loads(raw or "[]")
        return [str(item) for item in value] if isinstance(value, list) else []
    except Exception:  # noqa: BLE001
        return []


# ── 环境配置 ────────────────────────────────────────────────────────────────


def _oauth_clients() -> dict[str, Any]:
    raw = (os.environ.get("CONNECTOR_OAUTH_CLIENTS") or "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        _fail("CONNECTOR_OAUTH_CONFIG_INVALID", "CONNECTOR_OAUTH_CLIENTS 不是有效的 JSON", 503)
    if not isinstance(value, dict):
        _fail("CONNECTOR_OAUTH_CONFIG_INVALID", "CONNECTOR_OAUTH_CLIENTS 必须是 JSON 对象", 503)
    return value


def _client_secret(slug: str, *, required: bool = True, db: Session | None = None, version: str = "") -> str:
    if db is not None and version and slug.startswith("school-"):
        release = db.get(SchoolMarketRelease, (slug, version))
        credential = json.loads(release.config).get("credential") if release else None
        if credential:
            return decrypt_secret(credential)
    data = _oauth_clients()
    entry = data.get(slug)
    secret = ""
    if isinstance(entry, str):
        secret = entry.strip()
    elif isinstance(entry, dict):
        for key in ("clientSecret", "client_secret", "secret"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                secret = value.strip()
                break
    if not secret:
        if required:
            _fail(
                "CONNECTOR_OAUTH_SECRET_MISSING",
                f"后端未配置连接器 {slug} 的 OAuth client secret",
                400,
            )
        return ""
    return secret


def _callback_url() -> str:
    """回调地址：环境变量优先，默认取 API 前缀下的固定路径。

    绝对地址必须是 HTTPS（本机回环允许 HTTP，仅用于本地联调/测试）；
    默认值是根相对路径，由部署网关补全主机 —— 与需求约定一致。
    """
    raw = (os.environ.get("CONNECTOR_OAUTH_CALLBACK_URL") or "").strip()
    if not raw:
        return settings.APP_API_PREFIX.rstrip("/") + "/connector-market/oauth/callback"
    if raw.startswith("/"):
        return raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        _fail("CONNECTOR_OAUTH_CONFIG_INVALID", "CONNECTOR_OAUTH_CALLBACK_URL 不是合法的 URL", 503)
    if parts.scheme == "https" and parts.hostname:
        return raw
    if parts.scheme == "http" and is_loopback(parts.hostname):
        return raw
    _fail(
        "CONNECTOR_OAUTH_CONFIG_INVALID",
        "CONNECTOR_OAUTH_CALLBACK_URL 必须是 HTTPS（本机回环可用 HTTP）",
        503,
    )
    return raw  # pragma: no cover - 上一步必抛


# ── 上游 HTTP ───────────────────────────────────────────────────────────────


def _request_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        _fail("CONNECTOR_OAUTH_BAD_URL", "OAuth 服务地址不合法", 503)
    if parts.username or parts.password:
        _fail("CONNECTOR_OAUTH_BAD_URL", "OAuth 服务地址不能包含用户名或密码", 503)
    if not parts.hostname:
        _fail("CONNECTOR_OAUTH_BAD_URL", "OAuth 服务地址缺少主机名", 503)
    if parts.scheme == "https":
        return url
    if parts.scheme == "http" and is_loopback(parts.hostname):
        return url
    _fail("CONNECTOR_OAUTH_BAD_URL", "OAuth 服务地址必须是 HTTPS（本机回环可用 HTTP）", 503)
    return url  # pragma: no cover


def _post_form(url: str, data: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """POST 表单并解析 JSON。返回 (status, payload)；网络/解析错误直接抛业务异常。"""
    target = _request_url(url)
    try:
        with httpx.Client(
            timeout=httpx.Timeout(HTTP_TIMEOUT),
            follow_redirects=False,
            # 不读环境代理：token 请求必须直连已校验的 HTTPS 端点，
            # 也避免 NO_PROXY 里畸形条目（如裸 ::1）让客户端构造直接崩
            trust_env=False,
        ) as client:
            with client.stream(
                "POST",
                target,
                data=data,
                headers={"Accept": "application/json"},
            ) as response:
                status = response.status_code
                if 300 <= status < 400:
                    _fail(
                        "CONNECTOR_OAUTH_REDIRECT",
                        "OAuth 服务返回重定向，后端拒绝跟随",
                        502,
                    )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > MAX_HTTP_RESPONSE:
                        _fail(
                            "CONNECTOR_OAUTH_BAD_RESPONSE",
                            "OAuth 服务响应超过 1 MiB，已中止",
                            502,
                        )
                    chunks.append(chunk)
    except ConnectorMarketError:
        raise
    except httpx.TimeoutException:
        _fail("CONNECTOR_OAUTH_TIMEOUT", "OAuth 服务请求超时（30 秒）", 504)
    except httpx.HTTPError as exc:
        _fail("CONNECTOR_OAUTH_UNAVAILABLE", f"OAuth 服务请求失败：{type(exc).__name__}", 502)

    body = b"".join(chunks)
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _fail("CONNECTOR_OAUTH_BAD_RESPONSE", "OAuth 服务返回了无法解析的响应", 502)
    if not isinstance(payload, dict):
        _fail("CONNECTOR_OAUTH_BAD_RESPONSE", "OAuth 服务返回的响应不是 JSON 对象", 502)
    return status, payload


def _provider_message(status: int, payload: dict[str, Any]) -> str:
    error = str(payload.get("error") or "").strip()[:80]
    description = str(
        payload.get("error_description") or payload.get("message") or ""
    ).strip()[:200]
    message = f"OAuth 服务返回错误：{error}" if error else f"OAuth 服务返回 HTTP {status}"
    return f"{message}（{description}）" if description else message


def _tokens(payload: dict[str, Any], *, fallback_scopes: list[str]) -> dict[str, Any]:
    access = payload.get("access_token")
    if not isinstance(access, str) or not access.strip():
        _fail("CONNECTOR_OAUTH_BAD_RESPONSE", "OAuth 服务未返回 access_token", 502)
    refresh = payload.get("refresh_token")
    refresh_token = refresh.strip() if isinstance(refresh, str) else ""

    raw_expires = payload.get("expires_in")
    expires_at = None
    if raw_expires is not None or refresh_token:
        try:
            expires_in = int(raw_expires)
        except (TypeError, ValueError):
            expires_in = 3600
        if expires_in <= 0:
            expires_in = 3600
        expires_at = _now() + timedelta(seconds=min(expires_in, 30 * 24 * 3600))

    scopes = payload.get("scope")
    if isinstance(scopes, str):
        parsed = [part for part in _SCOPE_SPLIT_RE.split(scopes) if part]
    elif isinstance(scopes, list):
        parsed = [str(part) for part in scopes if str(part).strip()]
    else:
        parsed = list(fallback_scopes)

    account = ""
    for key in ("account", "login", "username"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            account = value.strip()[:128]
            break

    return {
        "access_token": access.strip(),
        "refresh_token": refresh_token,
        "expires_at": expires_at,
        "scopes": parsed[: market.MAX_SCOPES],
        "account": account,
    }


def _post_token(url: str, data: dict[str, str]) -> tuple[int, dict[str, Any]]:
    return _post_form(url, data)


# ── 绑定读写 ────────────────────────────────────────────────────────────────


def _binding(
    db: Session, tenant_id: int, user_id: int, slug: str
) -> Optional[ConnectorOAuthBinding]:
    return db.scalars(
        select(ConnectorOAuthBinding).where(
            ConnectorOAuthBinding.tenant_id == tenant_id,
            ConnectorOAuthBinding.user_id == user_id,
            ConnectorOAuthBinding.slug == slug,
        )
    ).first()


def _save_binding(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    slug: str,
    tokens: dict[str, Any],
) -> ConnectorOAuthBinding:
    row = _binding(db, tenant_id, user_id, slug)
    if row is None:
        row = ConnectorOAuthBinding(
            tenant_id=tenant_id, user_id=user_id, slug=slug,
            status=BINDING_STATUS_CONNECTED, account="",
        )
        db.add(row)
    row.status = BINDING_STATUS_CONNECTED
    row.account = str(tokens.get("account") or "")[:128]
    row.access_token_enc = encrypt_secret(tokens["access_token"])
    if tokens.get("refresh_token"):
        row.refresh_token_enc = encrypt_secret(tokens["refresh_token"])
    row.expires_at = tokens.get("expires_at")
    row.scopes_json = json.dumps(tokens.get("scopes") or [], ensure_ascii=False)
    row.updated_at = _now()
    db.flush()
    return row


# ── 公共 API ────────────────────────────────────────────────────────────────


def start(db: Session, ctx: PermissionContext, slug: str) -> dict[str, Any]:
    item, version, auth = market.get_latest_auth(db, ctx, slug)
    if auth["type"] != AUTH_TYPE_OAUTH:
        _fail("CONNECTOR_OAUTH_NOT_SUPPORTED", "该连接器未使用 OAuth 授权", 400)
    # secret 必须由服务端环境变量提供；缺失时明确 400，不用包内任何字段兜底
    _client_secret(item.slug, db=db, version=version.semver)
    redirect_uri = _callback_url()

    now = _now()
    # 清理一天前就过期的历史事务（可能残留 token 密文）
    db.execute(
        delete(ConnectorOAuthAttempt).where(
            ConnectorOAuthAttempt.tenant_id == ctx.tenant_id,
            ConnectorOAuthAttempt.user_id == ctx.user_id,
            ConnectorOAuthAttempt.expires_at < now - timedelta(days=1),
        )
    )
    # 同一连接器的旧 pending 事务作废，避免多窗口并发留下可用 state
    db.execute(
        update(ConnectorOAuthAttempt)
        .where(
            ConnectorOAuthAttempt.tenant_id == ctx.tenant_id,
            ConnectorOAuthAttempt.user_id == ctx.user_id,
            ConnectorOAuthAttempt.slug == item.slug,
            ConnectorOAuthAttempt.status == ATTEMPT_STATUS_PENDING,
        )
        .values(status=ATTEMPT_STATUS_CANCELLED, verifier_enc=None)
    )

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    attempt = ConnectorOAuthAttempt(
        id=str(uuid4()),
        state_hash=hashlib.sha256(state.encode("utf-8")).hexdigest(),
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        slug=item.slug,
        verifier_enc=encrypt_secret(verifier),
        status=ATTEMPT_STATUS_PENDING,
        expires_at=now + ATTEMPT_TTL,
        account="",
        scopes_json="[]",
        error="",
    )
    db.add(attempt)
    db.commit()

    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("utf-8")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    params = {
        "response_type": "code",
        "client_id": auth["client_id"],
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if auth["scopes"]:
        params["scope"] = " ".join(auth["scopes"])
    separator = "&" if urlsplit(auth["authorize_url"]).query else "?"
    return {
        "id": attempt.id,
        "url": auth["authorize_url"] + separator + urlencode(params),
    }


def callback(db: Session, *, state: str = "", code: str = "", error: str = "") -> tuple[str, int]:
    """OAuth 回跳（无登录态，只认 state）。返回 (文本, HTTP 状态码)。"""
    invalid = "授权请求已失效，请返回恩久桌面重新发起。"
    if not state:
        return invalid, 400
    attempt = db.scalars(
        select(ConnectorOAuthAttempt).where(
            ConnectorOAuthAttempt.state_hash
            == hashlib.sha256(state.encode("utf-8")).hexdigest()
        )
    ).first()
    if attempt is None:
        return invalid, 400

    now = _now()
    if attempt.status != ATTEMPT_STATUS_PENDING or not attempt.verifier_enc:
        return invalid, 400
    if attempt.expires_at <= now:
        attempt.status = ATTEMPT_STATUS_EXPIRED
        attempt.verifier_enc = None
        db.commit()
        return invalid, 400

    if error:
        attempt.status = (
            ATTEMPT_STATUS_CANCELLED if error == "access_denied" else ATTEMPT_STATUS_FAILED
        )
        attempt.error = str(error)[:200]
        attempt.verifier_enc = None
        db.commit()
        return "连接器授权未完成，请返回恩久桌面。", 200
    if not code:
        attempt.status = ATTEMPT_STATUS_FAILED
        attempt.error = "missing_code"
        attempt.verifier_enc = None
        db.commit()
        return "连接器授权失败，请返回恩久桌面重试。", 400

    user = db.get(User, attempt.user_id)
    if user is None or not user.is_active:
        attempt.status = ATTEMPT_STATUS_FAILED
        attempt.error = "user_inactive"
        attempt.verifier_enc = None
        db.commit()
        return "连接器授权失败，请返回恩久桌面重试。", 400
    # 用户换租户后旧事务不能再写进原租户的绑定
    ctx = permission_service.resolve_permission_context(db, user)
    current_tenant = ctx.tenant_id
    if int(current_tenant) != int(attempt.tenant_id):
        attempt.status = ATTEMPT_STATUS_FAILED
        attempt.error = "tenant_changed"
        attempt.verifier_enc = None
        db.commit()
        return "连接器授权失败，请返回恩久桌面重试。", 400

    try:
        item, version, auth = market.get_latest_auth(db, ctx, attempt.slug)
        if auth["type"] != AUTH_TYPE_OAUTH:
            _fail("CONNECTOR_OAUTH_NOT_SUPPORTED", "该连接器未使用 OAuth 授权", 400)
        secret = _client_secret(item.slug, db=db, version=version.semver)
        verifier = decrypt_secret(attempt.verifier_enc)
        status, payload = _post_token(
            auth["token_url"],
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _callback_url(),
                "client_id": auth["client_id"],
                "client_secret": secret,
                "code_verifier": verifier,
            },
        )
        if not 200 <= status < 300:
            _fail(
                "CONNECTOR_OAUTH_PROVIDER_ERROR",
                _provider_message(status, payload),
                502,
            )
        tokens = _tokens(payload, fallback_scopes=auth["scopes"])
    except (ConnectorMarketError, SecretDecryptError, HTTPException) as exc:
        attempt.status = ATTEMPT_STATUS_FAILED
        attempt.error = str(exc)[:500]
        attempt.verifier_enc = None
        db.commit()
        return "连接器授权失败，请返回恩久桌面重试。", 400

    _save_binding(
        db,
        tenant_id=attempt.tenant_id,
        user_id=attempt.user_id,
        slug=item.slug,
        tokens=tokens,
    )
    attempt.status = ATTEMPT_STATUS_COMPLETED
    attempt.access_token_enc = encrypt_secret(tokens["access_token"])
    attempt.token_expires_at = tokens["expires_at"]
    attempt.account = tokens["account"]
    attempt.scopes_json = json.dumps(tokens["scopes"], ensure_ascii=False)
    attempt.completed_at = _now()
    attempt.error = ""
    attempt.verifier_enc = None
    db.commit()
    return "连接器已连接，可以回到恩久桌面继续。", 200


def attempt_status(
    db: Session, ctx: PermissionContext, attempt_id: str
) -> dict[str, Any]:
    attempt = db.get(ConnectorOAuthAttempt, attempt_id)
    if attempt is None or (attempt.tenant_id, attempt.user_id) != (
        ctx.tenant_id,
        ctx.user_id,
    ):
        _fail("CONNECTOR_OAUTH_ATTEMPT_NOT_FOUND", "授权事务不存在", 404)
    require_if_managed(db, ctx, "connector", attempt.slug)

    now = _now()
    if attempt.status == ATTEMPT_STATUS_PENDING and attempt.expires_at <= now:
        attempt.status = ATTEMPT_STATUS_EXPIRED
        attempt.verifier_enc = None
        db.commit()

    access_token: Optional[str] = None
    expires_at: Optional[datetime] = None
    if attempt.status == ATTEMPT_STATUS_COMPLETED:
        within_window = bool(
            attempt.completed_at
            and now - attempt.completed_at <= ATTEMPT_TOKEN_WINDOW
        )
        if within_window and attempt.access_token_enc:
            try:
                access_token = decrypt_secret(attempt.access_token_enc)
                expires_at = attempt.token_expires_at
            except SecretDecryptError:
                access_token = None
        elif attempt.access_token_enc:
            # 窗口外清掉密文，避免长期保留可用的短期 token
            attempt.access_token_enc = None
            attempt.token_expires_at = None
            db.commit()

    return {
        "id": attempt.id,
        "status": attempt.status,
        "access_token": access_token,
        "expires_at": expires_at,
        "account": attempt.account or "",
        "scopes": _json_list(attempt.scopes_json),
        "completed_at": attempt.completed_at,
        "error": attempt.error or "",
    }


def refresh(db: Session, ctx: PermissionContext, slug: str) -> dict[str, Any]:
    _item, version, auth = market.get_latest_auth(db, ctx, slug)
    if auth["type"] != AUTH_TYPE_OAUTH:
        _fail("CONNECTOR_OAUTH_NOT_SUPPORTED", "该连接器未使用 OAuth 授权", 400)
    row = _binding(db, ctx.tenant_id, ctx.user_id, slug)
    if row is None or not row.refresh_token_enc:
        _fail("CONNECTOR_OAUTH_NOT_BOUND", "尚未完成授权，请先发起连接", 404)
    if row.status != BINDING_STATUS_CONNECTED:
        _fail("CONNECTOR_OAUTH_REAUTHORIZE", "授权已失效，请重新授权", 409)

    secret = _client_secret(slug, db=db, version=version.semver)
    try:
        refresh_token = decrypt_secret(row.refresh_token_enc)
    except SecretDecryptError:
        row.status = BINDING_STATUS_REAUTHORIZE
        row.access_token_enc = None
        row.refresh_token_enc = None
        row.expires_at = None
        db.commit()
        _fail("CONNECTOR_OAUTH_REAUTHORIZE", "授权凭据无法读取，请重新授权", 409)

    status, payload = _post_token(
        auth["token_url"],
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": auth["client_id"],
            "client_secret": secret,
        },
    )
    if not 200 <= status < 300:
        if str(payload.get("error") or "") == "invalid_grant":
            row.status = BINDING_STATUS_REAUTHORIZE
            row.access_token_enc = None
            row.refresh_token_enc = None
            row.expires_at = None
            db.commit()
            _fail("CONNECTOR_OAUTH_REAUTHORIZE", "授权已失效，请重新授权", 409)
        _fail("CONNECTOR_OAUTH_PROVIDER_ERROR", _provider_message(status, payload), 502)

    tokens = _tokens(payload, fallback_scopes=auth["scopes"])
    if not tokens["refresh_token"]:
        # 上游未轮换 refresh token 时保留旧值
        tokens["refresh_token"] = refresh_token
    _save_binding(
        db,
        tenant_id=ctx.tenant_id,
        user_id=ctx.user_id,
        slug=slug,
        tokens=tokens,
    )
    db.commit()
    return {
        "access_token": tokens["access_token"],
        "expires_at": tokens["expires_at"],
        "scopes": tokens["scopes"],
    }


def revoke(db: Session, ctx: PermissionContext, slug: str) -> dict[str, Any]:
    row = _binding(db, ctx.tenant_id, ctx.user_id, slug)
    if row is None:
        return {"revoked": True, "upstream_revoked": True, "error": ""}

    access_token = ""
    if row.access_token_enc:
        try:
            access_token = decrypt_secret(row.access_token_enc)
        except SecretDecryptError:
            access_token = ""

    auth: dict[str, Any] = {}
    try:
        _item, version, auth = market.get_latest_auth(db, ctx, slug)
    except (ConnectorMarketError, HTTPException):
        auth = {}

    revoke_url = str(auth.get("revoke_url") or "")
    upstream_error = ""
    if revoke_url and access_token:
        try:
            status, payload = _post_form(
                revoke_url,
                {
                    "token": access_token,
                    "token_type_hint": "access_token",
                    "client_id": str(auth.get("client_id") or ""),
                    "client_secret": _client_secret(slug, required=False, db=db, version=version.semver),
                },
            )
            if not 200 <= status < 300:
                upstream_error = _provider_message(status, payload)
        except ConnectorMarketError as exc:
            upstream_error = exc.message

    # 无论上游结果如何，本地绑定都必须删除，不能留下可用 token
    db.delete(row)
    db.commit()
    return {
        "revoked": True,
        "upstream_revoked": not upstream_error,
        "error": upstream_error[:500],
    }
