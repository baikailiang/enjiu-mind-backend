"""公开应用访问控制：IP 白名单、访问口令、每客户端日限额。"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import time
from typing import Optional

from fastapi import HTTPException, Request
from sqlalchemy import func, select

from app.core.config import settings
from app.models.workflow import WfWorkflowRun

GRANT_TTL_SECONDS = 12 * 60 * 60
_HEADER_GRANT = "x-app-access-token"
_HEADER_CODE = "x-app-access-code"


def client_key(request: Request) -> str:
    forwarded = str(request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    host = forwarded or (request.client.host if request.client else "") or ""
    return host[:64]


def _whitelist(app) -> list[str]:
    try:
        value = json.loads(getattr(app, "whitelist_json", "") or "[]")
    except (TypeError, ValueError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def ip_allowed(app, ip: str) -> bool:
    if not getattr(app, "whitelist_enabled", False):
        return True
    entries = _whitelist(app)
    if not entries:
        return True
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in entries:
        try:
            if address in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def _grant_signature(app, expires: int) -> str:
    secret = str(getattr(settings, "SECRET_KEY", "") or "")
    message = f"{int(app.id)}:{app.access_code_hash or ''}:{int(expires)}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def issue_grant(app) -> tuple[str, int]:
    expires = int(time.time()) + GRANT_TTL_SECONDS
    return f"{expires}.{_grant_signature(app, expires)}", expires


def verify_grant(app, token: str) -> bool:
    raw = str(token or "").strip()
    if "." not in raw:
        return False
    left, signature = raw.split(".", 1)
    try:
        expires = int(left)
    except ValueError:
        return False
    if expires < int(time.time()):
        return False
    return hmac.compare_digest(signature, _grant_signature(app, expires))


def code_matches(app, code: str) -> bool:
    if not getattr(app, "access_code_hash", None):
        return True
    digest = hashlib.sha256(str(code or "").encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, str(app.access_code_hash))


def _grant_ok(app, request: Request) -> bool:
    grant = str(request.headers.get(_HEADER_GRANT) or "").strip()
    if grant and verify_grant(app, grant):
        return True
    code = str(request.headers.get(_HEADER_CODE) or "").strip()
    return bool(code) and code_matches(app, code)


def ensure_access(app, request: Request, *, require_code: bool = True) -> str:
    """校验白名单与访问口令，返回客户端标识。"""
    client = client_key(request)
    if not ip_allowed(app, client):
        raise HTTPException(status_code=403, detail="当前 IP 不在应用的访问白名单内")
    if require_code and app.access_code_hash and not _grant_ok(app, request):
        raise HTTPException(status_code=401, detail="需要访问口令")
    return client


def check_client_daily_limit(db, app, client: str) -> None:
    limit = int(getattr(app, "client_daily_limit", 0) or 0)
    if limit <= 0:
        return
    used = int(
        db.scalar(
            select(func.count())
            .select_from(WfWorkflowRun)
            .where(
                WfWorkflowRun.tenant_id == int(app.tenant_id),
                WfWorkflowRun.app_id == int(app.id),
                WfWorkflowRun.client_key == client,
                func.date(WfWorkflowRun.created_at) == func.current_date(),
            )
        )
        or 0
    )
    if used >= limit:
        raise HTTPException(
            status_code=429,
            detail=f"当前客户端今日运行次数已达上限（{limit} 次）",
        )
