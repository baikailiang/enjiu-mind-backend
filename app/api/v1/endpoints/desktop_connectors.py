"""User-scoped OAuth and task grants for the desktop connector marketplace."""
import base64
import hashlib
import json
import secrets
from time import time
from typing import Annotated, Literal
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep
from app.core.config import settings
from app.core.secret_box import SecretDecryptError, decrypt_secret, encrypt_secret
from app.db.session import get_db
from app.models.desktop_connector import DesktopConnectorAttempt, DesktopConnectorBinding
from app.models.user import User
from app.services import desktop_github as github, permission_service

router = APIRouter(prefix="/desktop-connectors", tags=["桌面连接器"])
callback_router = APIRouter(prefix="/desktop-connectors", tags=["桌面连接器授权回调"])
Db = Annotated[Session, Depends(get_db)]
PROVIDER = "github"
LIST = "github_list_repositories"
READ = "github_read_document"
Identifier = Annotated[str, Field(min_length=36, max_length=36)]
Reference = Annotated[str, Field(min_length=20, max_length=2400)]
TASK_SECONDS = 3600


def now() -> int:
    return int(time())


def fail(status: int, code: str, message: str):
    raise HTTPException(status, detail={"code": code, "message": message})


def provider_error(exc: github.ProviderError):
    fail(exc.status, "reauthorization_required" if exc.code == "provider_auth" else exc.code, str(exc))


def availability(tenant_id: int) -> str | None:
    if str(tenant_id) in {part.strip() for part in settings.DESKTOP_GITHUB_DISABLED_TENANTS.split(",")}:
        return "学校已停用此连接器"
    try:
        url = urlsplit(settings.DESKTOP_GITHUB_CALLBACK_URL)
        valid = (url.scheme == "https" and url.hostname and not url.username and not url.password
                 and not url.query and not url.fragment and url.path.endswith("/desktop-connectors/github/callback"))
    except ValueError:
        valid = False
    if not (settings.DESKTOP_GITHUB_CLIENT_ID and settings.DESKTOP_GITHUB_CLIENT_SECRET and valid):
        return "后端尚未配置 GitHub App"
    return None


def require_available(tenant_id: int):
    reason = availability(tenant_id)
    if reason:
        fail(403, "connector_unavailable", reason)


def binding(db: Session, tenant: int, user: int, *, lock: bool = False):
    statement = select(DesktopConnectorBinding).where(
        DesktopConnectorBinding.tenant_id == tenant,
        DesktopConnectorBinding.user_id == user,
        DesktopConnectorBinding.provider == PROVIDER,
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return db.scalar(statement)


def require_binding(db: Session, ctx, ident: str):
    require_available(ctx.tenant_id)
    row = binding(db, ctx.tenant_id, ctx.user_id, lock=True)
    if not row or row.id != ident or row.status != "connected" or not row.credential:
        fail(409, "reauthorization_required", "该连接已断开或失效，请重新选择授权")
    return row


def pack(data: dict) -> str:
    return encrypt_secret(json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def unpack(value: str) -> dict:
    data = json.loads(decrypt_secret(value))
    if not isinstance(data, dict):
        raise ValueError("invalid object")
    return data


def mark_expired(db: Session, row: DesktopConnectorBinding):
    if row.status in {"revoking", "revoke_failed"}:
        return
    row.status, row.credential, row.last_activity = "reauthorize", None, now()
    db.commit()


def cancel_attempt(db: Session, row: DesktopConnectorBinding):
    if not row.attempt_id:
        return
    attempt = db.get(DesktopConnectorAttempt, row.attempt_id)
    if attempt and attempt.status == "pending":
        attempt.status, attempt.verifier = "cancelled", None
    row.attempt_id = None


def record_revoke_failure(db: Session, tenant: int, user: int, ident: str, version: int, message: str):
    current = binding(db, tenant, user, lock=True)
    if not current or current.id != ident or current.credential_version != version:
        return
    current.status = "revoke_failed"
    current.revoke_error = message[:500]
    current.last_activity = now()
    db.commit()


def use_provider(db: Session, row: DesktopConnectorBinding, operation):
    try:
        credential = unpack(row.credential or "")
    except ValueError:
        mark_expired(db, row)
        fail(409, "reauthorization_required", "连接器凭据无法读取，请重新授权")

    def refresh():
        if credential["refresh_expires"] <= now():
            raise github.ProviderError("provider_auth", 409, "GitHub 授权已过期，请重新授权")
        refreshed = github.exchange(grant_type="refresh_token", refresh_token=credential["refresh"])
        row.credential = pack(refreshed)
        db.flush()
        return refreshed

    refreshed = False
    try:
        if credential["expires"] <= now() + 30:
            credential = refresh()
            refreshed = True
        try:
            result = operation(credential["access"])
        except github.ProviderError as exc:
            if exc.code != "provider_auth" or refreshed:
                raise
            credential = refresh()
            result = operation(credential["access"])
        row.last_activity = now()
        db.commit()
        return result
    except github.ProviderError as exc:
        if exc.code == "provider_auth":
            mark_expired(db, row)
        else:
            # A successful rotation must survive a failed read.
            db.commit()
        provider_error(exc)


@router.get("/catalog")
def catalog(ctx: PermissionDep, db: Db):
    row = binding(db, ctx.tenant_id, ctx.user_id)
    reason = availability(ctx.tenant_id)
    return [{
        "id": PROVIDER, "name": "GitHub", "system": "GitHub",
        "description": "浏览 GitHub App 获准访问的仓库，引用选中的 README。",
        "scope": "只读 · 获准访问的仓库和所选 README", "kind": "oauth",
        "status": "unavailable" if reason else row.status if row else "disconnected",
        "bound": not reason and bool(row and row.status == "connected"),
        "available": reason is None, "unavailableReason": reason,
        "account": row.account if row and row.account else None,
        "bindingId": row.id if not reason and row and row.status == "connected" else None,
        "lastActivity": row.last_activity if row and row.last_activity else None,
        "revokeError": row.revoke_error if row and row.revoke_error else None,
        "tools": [LIST, READ],
    }]


@router.post("/github/authorize")
def authorize(ctx: PermissionDep, db: Db):
    require_available(ctx.tenant_id)
    row = binding(db, ctx.tenant_id, ctx.user_id, lock=True)
    if row and row.status == "revoking":
        fail(409, "disconnect_in_progress", "连接器正在解绑，请稍后重试")
    if not row:
        row = DesktopConnectorBinding(
            id=str(uuid4()), tenant_id=ctx.tenant_id, user_id=ctx.user_id, provider=PROVIDER,
            status="disconnected", account="", last_activity=0,
        )
        db.add(row)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            row = binding(db, ctx.tenant_id, ctx.user_id, lock=True)
            if not row:
                raise
    if row.attempt_id:
        previous = db.get(DesktopConnectorAttempt, row.attempt_id)
        if previous and previous.status == "pending":
            previous.status, previous.verifier = "cancelled", None
    db.execute(delete(DesktopConnectorAttempt).where(
        DesktopConnectorAttempt.tenant_id == ctx.tenant_id,
        DesktopConnectorAttempt.user_id == ctx.user_id,
        DesktopConnectorAttempt.expires_at < now() - 86400,
    ))
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    attempt = DesktopConnectorAttempt(
        id=str(uuid4()), state_hash=hashlib.sha256(state.encode()).hexdigest(),
        tenant_id=ctx.tenant_id, user_id=ctx.user_id, provider=PROVIDER,
        verifier=encrypt_secret(verifier), status="pending", expires_at=now() + 300,
    )
    db.add(attempt)
    row.attempt_id = attempt.id
    db.commit()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return {"id": attempt.id, "url": github.WEB + "/login/oauth/authorize?" + urlencode({
        "client_id": settings.DESKTOP_GITHUB_CLIENT_ID, "redirect_uri": settings.DESKTOP_GITHUB_CALLBACK_URL,
        "state": state, "code_challenge": challenge, "code_challenge_method": "S256", "scope": "offline_access",
    })}


@router.get("/attempts/{attempt_id}")
def attempt_status(attempt_id: str, ctx: PermissionDep, db: Db):
    attempt = db.get(DesktopConnectorAttempt, attempt_id)
    if not attempt or (attempt.tenant_id, attempt.user_id) != (ctx.tenant_id, ctx.user_id):
        fail(404, "not_found", "授权事务不存在")
    status = "expired" if attempt.status == "pending" and attempt.expires_at <= now() else attempt.status
    return {"status": status}


@callback_router.get("/github/callback", response_class=PlainTextResponse, include_in_schema=False)
def callback(db: Db, state: str = Query(default="", max_length=120),
             code: str = Query(default="", max_length=1024), error: str = Query(default="", max_length=120)):
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    attempt = db.scalar(select(DesktopConnectorAttempt).where(
        DesktopConnectorAttempt.state_hash == hashlib.sha256(state.encode()).hexdigest()
    ))
    invalid = "授权请求已失效，请返回恩久桌面重新发起。"
    if not attempt:
        return PlainTextResponse(invalid, 400, headers=headers)
    row = binding(db, attempt.tenant_id, attempt.user_id, lock=True)
    db.refresh(attempt)
    if (not row or row.status == "revoking" or row.attempt_id != attempt.id or attempt.status != "pending"
            or not attempt.verifier or attempt.expires_at <= now()):
        return PlainTextResponse(invalid, 400, headers=headers)
    user = db.get(User, attempt.user_id)
    allowed = bool(user and user.is_active and not availability(attempt.tenant_id)
                   and permission_service.resolve_permission_context(db, user).tenant_id == attempt.tenant_id)
    success = False
    if not allowed or error or not code:
        attempt.status = "cancelled" if error == "access_denied" else "failed"
    else:
        try:
            credentials = github.exchange(code=code, redirect_uri=settings.DESKTOP_GITHUB_CALLBACK_URL,
                                          code_verifier=decrypt_secret(attempt.verifier))
            account = github.account(credentials["access"])
        except (github.ProviderError, SecretDecryptError):
            attempt.status = "failed"
        else:
            row.id, row.status, row.account = str(uuid4()), "connected", account
            row.credential, row.last_activity = pack(credentials), now()
            row.credential_version += 1
            row.revoke_requested_at, row.revoke_error = None, None
            attempt.status, success = "completed", True
    attempt.verifier = None
    row.attempt_id = None
    db.commit()
    return PlainTextResponse(
        "GitHub 已连接，可以回到恩久桌面继续。" if success else "GitHub 授权未完成，请返回恩久桌面。",
        headers=headers,
    )


@router.delete("/github/binding")
def disconnect(ctx: PermissionDep, db: Db):
    row = binding(db, ctx.tenant_id, ctx.user_id, lock=True)
    if not row:
        return {"upstreamRevoked": True}
    if row.status == "disconnected" and not row.credential and not row.attempt_id:
        return {"upstreamRevoked": True}
    if (row.status == "revoking" and row.revoke_requested_at
            and now() - row.revoke_requested_at < 30):
        return {"upstreamRevoked": False, "status": "revoking",
                "error": "连接器正在解绑，请稍后重试"}

    credential = row.credential
    ident, version = row.id, row.credential_version or 1
    cancel_attempt(db, row)
    row.status, row.revoke_requested_at, row.revoke_error = "revoking", now(), None
    db.commit()

    if not credential:
        current = binding(db, ctx.tenant_id, ctx.user_id, lock=True)
        if current and current.id == ident and current.credential_version == version:
            current.attempt_id, current.credential, current.status, current.account = None, None, "disconnected", ""
            current.revoke_requested_at, current.revoke_error, current.last_activity = None, None, now()
            db.commit()
        return {"upstreamRevoked": True}

    def rotate():
        nonlocal version, credential
        data = unpack(credential)
        refreshed = github.exchange(grant_type="refresh_token", refresh_token=data["refresh"])
        current = binding(db, ctx.tenant_id, ctx.user_id, lock=True)
        if not current or current.id != ident or current.credential_version != version:
            raise github.AlreadyRevoked()
        current.credential = pack(refreshed)
        current.credential_version += 1
        version = current.credential_version
        credential = refreshed
        db.commit()
        return refreshed["access"]

    try:
        data = unpack(credential)
        token = data["access"]
        if data.get("expires", 0) <= now() + 30:
            token = rotate()
        try:
            github.revoke(token)
        except github.ProviderError as exc:
            if exc.code != "provider_auth":
                raise
            github.revoke(rotate())
    except github.AlreadyRevoked:
        pass
    except (ValueError, KeyError, SecretDecryptError, github.ProviderError) as exc:
        record_revoke_failure(db, ctx.tenant_id, ctx.user_id, ident, version, str(exc))
        return {"upstreamRevoked": False, "status": "revoke_failed", "error": str(exc)}

    current = binding(db, ctx.tenant_id, ctx.user_id, lock=True)
    if not current or current.id != ident or current.credential_version != version:
        return {"upstreamRevoked": True, "stale": True}
    current.attempt_id, current.credential, current.status, current.account = None, None, "disconnected", ""
    current.revoke_requested_at, current.revoke_error, current.last_activity = None, None, now()
    db.commit()
    return {"upstreamRevoked": True}


@router.post("/bindings/{ident}/test")
def test(ident: str, ctx: PermissionDep, db: Db):
    row = require_binding(db, ctx, ident)
    return {"account": use_provider(db, row, github.account)}


@router.get("/bindings/{ident}/repositories")
def repositories(ident: str, ctx: PermissionDep, db: Db):
    return use_provider(db, require_binding(db, ctx, ident), github.repositories)


class RepositoryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str = Field(min_length=3, max_length=140)


@router.post("/bindings/{ident}/document")
def document(ident: str, body: RepositoryBody, ctx: PermissionDep, db: Db):
    row = require_binding(db, ctx, ident)
    source = use_provider(db, row, lambda token: github.readme(token, body.repository))
    return {**source, "bindingId": ident, "ref": pack({
        "type": "desktop-source", "tenant": ctx.tenant_id, "user": ctx.user_id, "binding": ident, "source": source,
    })}


class GrantBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bindingId: Identifier
    browse: bool = False
    sources: list[Reference] = Field(default_factory=list, max_length=8)


@router.post("/task-grants")
def task_grant(body: GrantBody, ctx: PermissionDep, db: Db):
    row = require_binding(db, ctx, body.bindingId)
    if not body.browse and not body.sources:
        fail(422, "empty_selection", "请选择连接器或外部资料")
    sources = {}
    for index, ref in enumerate(dict.fromkeys(body.sources), 1):
        try:
            data = unpack(ref)
            if (data["type"], data["tenant"], data["user"], data["binding"]) != (
                "desktop-source", ctx.tenant_id, ctx.user_id, row.id
            ):
                raise ValueError()
            sources[f"document-{index}"] = data["source"]
        except (KeyError, ValueError):
            fail(403, "source_not_allowed", "资料未获本账号授权，请重新选择")
    grant = pack({
        "type": "desktop-task", "tenant": ctx.tenant_id, "user": ctx.user_id, "binding": row.id,
        "expires": now() + TASK_SECONDS, "browse": body.browse, "sources": sources,
    })
    return {"grant": grant, "documents": [{"id": name, **source} for name, source in sources.items()]}


class CallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant: str = Field(min_length=20, max_length=24_000)
    tool: Literal["github_list_repositories", "github_read_document"]
    document: str = Field(default="", max_length=32)


@router.post("/calls")
def call(body: CallBody, ctx: PermissionDep, db: Db):
    try:
        grant = unpack(body.grant)
        if ((grant["type"], grant["tenant"], grant["user"]) != ("desktop-task", ctx.tenant_id, ctx.user_id)
                or grant["expires"] <= now()):
            raise ValueError()
    except (KeyError, ValueError, TypeError):
        fail(403, "invalid_grant", "本轮连接器授权已失效")
    row = require_binding(db, ctx, grant["binding"])
    if body.tool == LIST and grant["browse"]:
        return {"repositories": use_provider(db, row, github.repositories)}
    if body.tool == READ and body.document in grant["sources"]:
        return use_provider(db, row, lambda token: github.read_document(token, grant["sources"][body.document]))
    fail(403, "tool_not_allowed", "本轮未授权该工具或资料")