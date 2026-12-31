import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from datetime import timedelta
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_active_user, get_db, oauth2_scheme
from app.core.config import settings
from app.core.security import create_access_token, decode_access_token
from app.models.desktop_session import DesktopSession
from app.models.user import User
from app.services.permission_service import resolve_permission_context

router = APIRouter(prefix="/desktop-auth", tags=["桌面端登录"])
Db = Annotated[Session, Depends(get_db)]
ActiveUser = Annotated[User, Depends(get_current_active_user)]
Bearer = Annotated[str, Depends(oauth2_scheme)]
LOGIN_LIFETIME = 300
URL_SAFE = r"^[A-Za-z0-9_-]+$"


class Start(BaseModel):
    state: str = Field(min_length=43, max_length=43, pattern=URL_SAFE)
    code_challenge: str = Field(min_length=43, max_length=43, pattern=URL_SAFE)


class Request(BaseModel):
    request: str = Field(min_length=1, max_length=2048)


class Exchange(Request):
    code: str = Field(min_length=43, max_length=43, pattern=URL_SAFE)
    state: str = Field(min_length=43, max_length=43, pattern=URL_SAFE)
    code_verifier: str = Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9._~-]+$")


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _school_config() -> dict | None:
    raw = (os.getenv("DESKTOP_SCHOOL_CONFIG_PATH") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    payload = value.get("payload") if isinstance(value, dict) else None
    signature = value.get("signature") if isinstance(value, dict) else None
    if not isinstance(payload, dict) or payload.get("format") != "steplume-school-config-1":
        return None
    if not isinstance(payload.get("schoolName"), str) or not isinstance(payload.get("tenantCode"), str):
        return None
    if not isinstance(signature, dict) or signature.get("alg") != "Ed25519":
        return None
    if not isinstance(signature.get("keyId"), str) or not isinstance(signature.get("value"), str):
        return None
    return value


@router.get("/health")
def health(response: Response):
    _no_store(response)
    config = _school_config()
    version = None
    if config:
        try:
            version = int(config["payload"].get("configVersion"))
        except (TypeError, ValueError):
            version = None
    result = {"ok": True, "desktopLoginEnabled": True}
    if version is not None:
        result["configVersion"] = version
    return result


@router.get("/config")
def school_config(response: Response):
    _no_store(response)
    config = _school_config()
    if not config:
        raise HTTPException(404, "学校桌面配置尚未下发")
    return JSONResponse(config, headers={"Cache-Control": "no-store"})


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _request_claims(value: str) -> dict:
    claims = decode_access_token(value)
    if not claims or claims.get("type") != "desktop_login_request":
        raise HTTPException(400, "登录请求已失效，请从桌面端重新发起")
    return claims


def _identity(db: Session, user: User, expires_at: int) -> dict:
    context = resolve_permission_context(db, user)
    return {"username": user.username, "user_id": user.id, "tenant_id": context.tenant_id, "expires_at": expires_at}


def _session_response(db: Session, user: User, session_id: str, expires_at: int) -> dict:
    identity = _identity(db, user, expires_at)
    token = create_access_token(user.id, timedelta(seconds=max(1, expires_at - int(time.time()))),
                                {"desktop_session": session_id})
    return {**identity, "access_token": token}


@router.post("/start")
def start(body: Start, response: Response):
    # 登录请求本身不具备访问权限，也无需提前写入数据库。
    _no_store(response)
    return {"request": create_access_token(
        str(uuid4()), timedelta(seconds=LOGIN_LIFETIME),
        {"type": "desktop_login_request", "state": body.state, "challenge": body.code_challenge},
    )}


@router.post("/authorize")
def authorize(body: Request, user: ActiveUser, token: Bearer, db: Db, response: Response):
    browser_claims = decode_access_token(token) or {}
    if browser_claims.get("scope") or browser_claims.get("desktop_session"):
        raise HTTPException(401, "请在浏览器登录后确认")
    claims = _request_claims(body.request)
    code = secrets.token_urlsafe(32)
    db.execute(delete(DesktopSession).where(DesktopSession.expires_at <= int(time.time())))
    db.add(DesktopSession(id=claims["sub"], user_id=user.id, code_digest=_digest(code), expires_at=claims["exp"]))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "该请求已确认，请返回桌面端或重新发起登录") from None
    _no_store(response)
    return {"code": code, "state": claims["state"]}


@router.post("/exchange")
def exchange(body: Exchange, db: Db, response: Response):
    claims = _request_claims(body.request)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(body.code_verifier.encode("ascii")).digest()).decode().rstrip("=")
    if not secrets.compare_digest(body.state, claims["state"]) or not secrets.compare_digest(challenge, claims["challenge"]):
        raise HTTPException(400, "登录校验失败，请重新发起")
    now = int(time.time())
    row = db.get(DesktopSession, claims["sub"])
    user = db.get(User, row.user_id) if row else None
    if not user or not user.is_active:
        raise HTTPException(401, "账号不可用或登录请求未确认")
    expires_at = now + settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    changed = db.execute(
        update(DesktopSession)
        .where(DesktopSession.id == claims["sub"], DesktopSession.code_digest == _digest(body.code),
               DesktopSession.revoked_at.is_(None), DesktopSession.expires_at > now)
        .values(code_digest=None, expires_at=expires_at)
    )
    if changed.rowcount != 1:
        raise HTTPException(400, "授权码已使用或过期，请重新发起登录")
    result = _session_response(db, user, claims["sub"], expires_at)
    db.commit()
    _no_store(response)
    return result


@router.post("/adopt")
def adopt(user: ActiveUser, token: Bearer, db: Db, response: Response):
    """把旧桌面端仍有效的加密登录凭据换为可撤销的桌面会话。"""
    claims = decode_access_token(token) or {}
    if claims.get("desktop_session") or claims.get("scope") or not isinstance(claims.get("exp"), int):
        raise HTTPException(400, "当前凭据已经绑定桌面会话")
    session_id = str(uuid4())
    expires_at = int(claims["exp"])
    db.add(DesktopSession(id=session_id, user_id=user.id, expires_at=expires_at))
    result = _session_response(db, user, session_id, expires_at)
    db.commit()
    _no_store(response)
    return result


@router.get("/session")
def current(user: ActiveUser, token: Bearer, db: Db, response: Response):
    claims = decode_access_token(token) or {}
    if not claims.get("desktop_session"):
        raise HTTPException(401, "请先完成桌面端登录")
    _no_store(response)
    return _identity(db, user, int(claims["exp"]))


@router.post("/logout", status_code=204)
def logout(user: ActiveUser, token: Bearer, db: Db):
    claims = decode_access_token(token) or {}
    session_id = claims.get("desktop_session")
    if not session_id:
        raise HTTPException(401, "请先完成桌面端登录")
    db.execute(update(DesktopSession).where(DesktopSession.id == session_id, DesktopSession.user_id == user.id)
               .values(revoked_at=int(time.time())))
    db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
