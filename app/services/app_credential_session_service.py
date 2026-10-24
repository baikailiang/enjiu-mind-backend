"""扫码创建钉钉/飞书应用的临时会话（Redis）。

只服务于「应用分享与接入」里的可选扫码入口。现有手动填写 App ID / Secret
的链路完全不受影响；Redis 不可用时接口返回 503，前端回退到手动填写。

会话状态放 Redis，状态接口现场轮询平台，因此多进程/多副本后端也能工作，
不依赖某个进程内的后台任务。
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from app.core.config import settings
from app.core.secret_box import decrypt_secret, encrypt_secret

log = logging.getLogger("app.services.app_credential_session")

PLATFORM_DINGTALK = "dingtalk"
PLATFORM_FEISHU = "feishu"

_DINGTALK_BASE = "https://oapi.dingtalk.com/app/registration"
_FEISHU_URL = "https://accounts.feishu.cn/oauth/v1/app/registration"
_FEISHU_LARK_URL = "https://accounts.larksuite.com/oauth/v1/app/registration"

_SESSION_PREFIX = "wf:app-cred:session:"
_ACTIVE_PREFIX = "wf:app-cred:active:"
_LOCK_PREFIX = "wf:app-cred:lock:"


class CredentialSessionError(RuntimeError):
    """扫码会话的可读错误。"""


class CredentialSessionUnavailable(CredentialSessionError):
    """Redis 不可用：前端应回退到手动填写。"""


class CredentialRegistrationError(CredentialSessionError):
    """钉钉/飞书注册接口调用失败。"""


def _ttl() -> int:
    try:
        return max(120, int(settings.APP_CREDENTIAL_SESSION_TTL_SECONDS or 600))
    except (TypeError, ValueError):
        return 600


def _source() -> str:
    return str(settings.APP_CREDENTIAL_REGISTRATION_SOURCE or "enjiu-mind")


def _redis_client():
    import redis.asyncio as aioredis

    return aioredis.from_url(
        settings.REDIS_URI,
        encoding="utf-8",
        decode_responses=True,
        socket_connect_timeout=3,
        socket_timeout=3,
    )


def _session_key(session_id: str) -> str:
    return f"{_SESSION_PREFIX}{session_id}"


def _active_key(*, tenant_id: int, app_id: int, platform: str, user_id: int) -> str:
    return f"{_ACTIVE_PREFIX}{tenant_id}:{app_id}:{platform}:{user_id}"


def _lock_key(session_id: str) -> str:
    return f"{_LOCK_PREFIX}{session_id}"


async def _post_json(url: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(url, json=body)
    except httpx.HTTPError as exc:
        raise CredentialRegistrationError("钉钉授权服务连接失败，请稍后重试") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise CredentialRegistrationError("钉钉授权服务返回了无法识别的内容") from exc
    if response.status_code >= 400:
        raise CredentialRegistrationError(
            f"钉钉授权服务返回 HTTP {response.status_code}"
        )
    return payload if isinstance(payload, dict) else {}


async def _post_form(url: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(url, data=body)
    except httpx.HTTPError as exc:
        raise CredentialRegistrationError("飞书授权服务连接失败，请稍后重试") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise CredentialRegistrationError("飞书授权服务返回了无法识别的内容") from exc
    if response.status_code >= 400:
        raise CredentialRegistrationError(
            f"飞书授权服务返回 HTTP {response.status_code}"
        )
    return payload if isinstance(payload, dict) else {}


def _feishu_qr_url(uri: str) -> str:
    parsed = urlparse(uri)
    params = parse_qs(parsed.query)
    params["from"] = ["sdk"]
    params["tp"] = ["sdk"]
    params["source"] = [f"python-sdk/{_source()}"]
    return urlunparse(parsed._replace(query=urlencode(params, doseq=True)))


def _remaining_ttl(state: dict[str, Any], fallback: int = 60) -> int:
    try:
        return max(30, int(state.get("expire_at") or 0) - int(time.time()))
    except (TypeError, ValueError):
        return fallback


async def _store_new_session(
    client,
    *,
    tenant_id: int,
    app_id: int,
    user_id: int,
    platform: str,
    state: dict[str, Any],
) -> dict[str, Any]:
    session_id = secrets.token_urlsafe(24)
    active = _active_key(
        tenant_id=int(tenant_id),
        app_id=int(app_id),
        platform=platform,
        user_id=int(user_id),
    )
    old = await client.get(active)
    if old:
        await client.delete(_session_key(str(old)))
    state["created_at"] = int(time.time())
    ttl = _ttl()
    await client.set(
        _session_key(session_id),
        json.dumps(state, ensure_ascii=False),
        ex=ttl,
    )
    await client.set(active, session_id, ex=ttl)
    log.info(
        "扫码建应用会话已创建：platform=%s tenant=%s app=%s session=%s",
        platform,
        tenant_id,
        app_id,
        session_id[:8],
    )
    return {
        "session_id": session_id,
        "qr_url": str(state.get("qr_url") or ""),
        "expire_at": int(state.get("expire_at") or 0),
    }


async def create_dingtalk_session(
    *, tenant_id: int, app_id: int, user_id: int
) -> dict[str, Any]:
    try:
        async with _redis_client() as client:
            await client.ping()
            init = await _post_json(f"{_DINGTALK_BASE}/init", {"source": _source()})
            if int(init.get("errcode", -1)) != 0:
                raise CredentialRegistrationError(
                    str(init.get("errmsg") or "钉钉注册初始化失败")
                )
            nonce = str(init.get("nonce") or "").strip()
            if not nonce:
                raise CredentialRegistrationError("钉钉注册接口没有返回 nonce")

            begin = await _post_json(
                f"{_DINGTALK_BASE}/begin", {"nonce": nonce}
            )
            if int(begin.get("errcode", -1)) != 0:
                raise CredentialRegistrationError(
                    str(begin.get("errmsg") or "钉钉扫码授权初始化失败")
                )
            device_code = str(begin.get("device_code") or "").strip()
            qr_url = str(begin.get("verification_uri_complete") or "").strip()
            if not device_code or not qr_url:
                raise CredentialRegistrationError("钉钉注册接口没有返回二维码")
            try:
                expires_in = int(begin.get("expires_in") or 600)
            except (TypeError, ValueError):
                expires_in = 600
            try:
                interval = int(begin.get("interval") or 5)
            except (TypeError, ValueError):
                interval = 5
            ttl = min(max(120, expires_in), _ttl())
            state = {
                "platform": PLATFORM_DINGTALK,
                "tenant_id": int(tenant_id),
                "app_id": int(app_id),
                "user_id": int(user_id),
                "status": "waiting",
                "qr_url": qr_url,
                "expire_at": int(time.time()) + ttl,
                "device_code": device_code,
                "interval": max(2, min(interval, 30)),
                "credentials_encrypted": None,
                "error": None,
            }
            return await _store_new_session(
                client,
                tenant_id=tenant_id,
                app_id=app_id,
                user_id=user_id,
                platform=PLATFORM_DINGTALK,
                state=state,
            )
    except CredentialSessionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CredentialSessionUnavailable(
            "扫码创建暂不可用，请手动填写 App ID/Secret"
        ) from exc


async def create_feishu_session(
    *, tenant_id: int, app_id: int, user_id: int
) -> dict[str, Any]:
    try:
        async with _redis_client() as client:
            await client.ping()
            init = await _post_form(_FEISHU_URL, {"action": "init"})
            methods = init.get("supported_auth_methods") or []
            if "client_secret" not in methods:
                raise CredentialRegistrationError(
                    "飞书当前不支持扫码创建应用，请手动填写 App ID/Secret"
                )
            begin = await _post_form(
                _FEISHU_URL,
                {
                    "action": "begin",
                    "archetype": "PersonalAgent",
                    "auth_method": "client_secret",
                    "request_user_info": "open_id",
                },
            )
            device_code = str(begin.get("device_code") or "").strip()
            verification_uri = str(
                begin.get("verification_uri_complete") or ""
            ).strip()
            if not device_code or not verification_uri:
                raise CredentialRegistrationError("飞书注册接口没有返回二维码")
            try:
                expires_in = int(begin.get("expires_in") or 600)
            except (TypeError, ValueError):
                expires_in = 600
            try:
                interval = int(begin.get("interval") or 5)
            except (TypeError, ValueError):
                interval = 5
            ttl = min(max(120, expires_in), _ttl())
            state = {
                "platform": PLATFORM_FEISHU,
                "tenant_id": int(tenant_id),
                "app_id": int(app_id),
                "user_id": int(user_id),
                "status": "waiting",
                "qr_url": _feishu_qr_url(verification_uri),
                "expire_at": int(time.time()) + ttl,
                "device_code": device_code,
                "interval": max(2, min(interval, 30)),
                "domain": _FEISHU_URL,
                "credentials_encrypted": None,
                "error": None,
            }
            return await _store_new_session(
                client,
                tenant_id=tenant_id,
                app_id=app_id,
                user_id=user_id,
                platform=PLATFORM_FEISHU,
                state=state,
            )
    except CredentialSessionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CredentialSessionUnavailable(
            "扫码创建暂不可用，请手动填写 App ID/Secret"
        ) from exc


async def _load_session(
    client,
    session_id: str,
    *,
    tenant_id: int,
    app_id: int,
    user_id: int,
    platform: str,
) -> Optional[dict[str, Any]]:
    raw = await client.get(_session_key(session_id))
    if not raw:
        return None
    try:
        state = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    if (
        state.get("tenant_id") != int(tenant_id)
        or state.get("app_id") != int(app_id)
        or state.get("user_id") != int(user_id)
        or state.get("platform") != platform
    ):
        return None
    return state


async def _save_session(client, session_id: str, state: dict[str, Any], ttl: int) -> None:
    await client.set(
        _session_key(session_id),
        json.dumps(state, ensure_ascii=False),
        ex=max(30, int(ttl)),
    )


async def _poll_dingtalk(state: dict[str, Any]) -> dict[str, Any]:
    payload = await _post_json(
        f"{_DINGTALK_BASE}/poll", {"device_code": state.get("device_code")}
    )
    if int(payload.get("errcode", -1)) != 0:
        message = str(payload.get("errmsg") or "钉钉授权轮询失败")
        return {"status": "error", "error": message}
    status = str(payload.get("status") or "").upper()
    if status == "SUCCESS":
        client_id = str(payload.get("client_id") or "").strip()
        client_secret = str(payload.get("client_secret") or "").strip()
        if not client_id or not client_secret:
            return {"status": "error", "error": "钉钉没有返回应用凭据"}
        return {
            "status": "success",
            "credentials": {
                "client_id": client_id,
                "client_secret": client_secret,
            },
        }
    if status == "FAIL":
        return {
            "status": "error",
            "error": str(payload.get("fail_reason") or "钉钉授权失败"),
        }
    if status == "EXPIRED":
        return {"status": "error", "error": "二维码已过期"}
    return {"status": "waiting"}


async def _poll_feishu(state: dict[str, Any]) -> dict[str, Any]:
    domain = str(state.get("domain") or _FEISHU_URL)
    payload = await _post_form(
        domain, {"action": "poll", "device_code": state.get("device_code")}
    )
    client_id = str(payload.get("client_id") or "").strip()
    client_secret = str(payload.get("client_secret") or "").strip()
    if client_id and client_secret:
        return {
            "status": "success",
            "credentials": {
                "client_id": client_id,
                "client_secret": client_secret,
            },
        }
    user_info = payload.get("user_info") or {}
    if (
        isinstance(user_info, dict)
        and user_info.get("tenant_brand") == "lark"
        and domain != _FEISHU_LARK_URL
    ):
        return {"status": "waiting", "domain": _FEISHU_LARK_URL}
    error = str(payload.get("error") or "")
    if error == "authorization_pending":
        return {"status": "waiting"}
    if error == "slow_down":
        try:
            interval = int(state.get("interval") or 5) + 5
        except (TypeError, ValueError):
            interval = 10
        return {"status": "waiting", "interval": interval}
    if error == "access_denied":
        return {"status": "error", "error": "用户拒绝了授权"}
    if error == "expired_token":
        return {"status": "error", "error": "二维码已过期"}
    description = str(payload.get("error_description") or "").strip()
    return {
        "status": "error",
        "error": description or "飞书授权轮询失败",
    }


async def poll_session(
    *,
    tenant_id: int,
    app_id: int,
    user_id: int,
    platform: str,
    session_id: str,
) -> Optional[dict[str, Any]]:
    try:
        async with _redis_client() as client:
            state = await _load_session(
                client,
                session_id,
                tenant_id=tenant_id,
                app_id=app_id,
                user_id=user_id,
                platform=platform,
            )
            if state is None:
                return None
            if state.get("status") != "waiting":
                return state
            if int(state.get("expire_at") or 0) <= int(time.time()):
                state["status"] = "error"
                state["error"] = "二维码已过期"
                await _save_session(client, session_id, state, 60)
                await client.delete(
                    _active_key(
                        tenant_id=tenant_id,
                        app_id=app_id,
                        platform=platform,
                        user_id=user_id,
                    )
                )
                return state

            lock = _lock_key(session_id)
            acquired = await client.set(lock, "1", nx=True, ex=10)
            if not acquired:
                return state
            try:
                result = (
                    await _poll_dingtalk(state)
                    if platform == PLATFORM_DINGTALK
                    else await _poll_feishu(state)
                )
                if result.get("status") == "success":
                    state["status"] = "success"
                    state["error"] = None
                    state["credentials_encrypted"] = encrypt_secret(
                        json.dumps(
                            result.get("credentials") or {},
                            ensure_ascii=False,
                        )
                    )
                    await client.delete(
                        _active_key(
                            tenant_id=tenant_id,
                            app_id=app_id,
                            platform=platform,
                            user_id=user_id,
                        )
                    )
                    await _save_session(client, session_id, state, 180)
                elif result.get("status") == "error":
                    state["status"] = "error"
                    state["error"] = str(result.get("error") or "授权失败")
                    await client.delete(
                        _active_key(
                            tenant_id=tenant_id,
                            app_id=app_id,
                            platform=platform,
                            user_id=user_id,
                        )
                    )
                    await _save_session(client, session_id, state, 60)
                else:
                    if result.get("interval"):
                        state["interval"] = result["interval"]
                    if result.get("domain"):
                        state["domain"] = result["domain"]
                    await _save_session(
                        client, session_id, state, _remaining_ttl(state)
                    )
                return state
            finally:
                await client.delete(lock)
    except CredentialSessionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CredentialSessionUnavailable(
            "扫码创建暂不可用，请手动填写 App ID/Secret"
        ) from exc


def _decrypt_credentials(state: dict[str, Any]) -> dict[str, str]:
    raw = state.get("credentials_encrypted")
    if not raw:
        raise CredentialSessionError("凭据尚未就绪，请稍后重试")
    try:
        payload = json.loads(decrypt_secret(str(raw)))
    except Exception as exc:  # noqa: BLE001
        raise CredentialSessionError("凭据读取失败，请重新扫码") from exc
    if not isinstance(payload, dict):
        raise CredentialSessionError("凭据读取失败，请重新扫码")
    return {
        "client_id": str(payload.get("client_id") or ""),
        "client_secret": str(payload.get("client_secret") or ""),
    }


def public_status(state: dict[str, Any]) -> dict[str, Any]:
    status = str(state.get("status") or "pending")
    data: dict[str, Any] = {
        "status": status,
        "qr_url": state.get("qr_url"),
        "error": state.get("error"),
    }
    if status == "success":
        data.update(_decrypt_credentials(state))
    return data


async def cancel_session(
    *,
    tenant_id: int,
    app_id: int,
    user_id: int,
    platform: str,
    session_id: str,
) -> bool:
    try:
        async with _redis_client() as client:
            state = await _load_session(
                client,
                session_id,
                tenant_id=tenant_id,
                app_id=app_id,
                user_id=user_id,
                platform=platform,
            )
            if state is None:
                return False
            await client.delete(_session_key(session_id))
            await client.delete(
                _active_key(
                    tenant_id=tenant_id,
                    app_id=app_id,
                    platform=platform,
                    user_id=user_id,
                )
            )
            return True
    except CredentialSessionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CredentialSessionUnavailable(
            "扫码创建暂不可用，请手动填写 App ID/Secret"
        ) from exc
