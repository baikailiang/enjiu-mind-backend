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
PLATFORM_WECOM_BOT = "wecom_bot"

_DINGTALK_BASE = "https://oapi.dingtalk.com/app/registration"
_FEISHU_URL = "https://accounts.feishu.cn/oauth/v1/app/registration"
_FEISHU_LARK_URL = "https://accounts.larksuite.com/oauth/v1/app/registration"

#: 企业微信「智能机器人」扫码创建。这是未公开接口，与 LangBot 的实现一致：
#: generate 返回 scode + auth_url（二维码内容），再用 scode 轮询 query_result。
_WECOM_QR_GENERATE = "https://work.weixin.qq.com/ai/qc/generate"
_WECOM_QR_QUERY = "https://work.weixin.qq.com/ai/qc/query_result"
#: 企微二维码有效期约 5 分钟，轮询节奏 3 秒。
_WECOM_QR_TTL_SECONDS = 300
_WECOM_QR_INTERVAL_SECONDS = 3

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


def _http_error_message(label: str, response, payload: Any) -> str:
    """把平台的错误体拼进提示里，别只留一个状态码。"""
    detail = ""
    if isinstance(payload, dict):
        detail = str(
            payload.get("error_description")
            or payload.get("error")
            or payload.get("errmsg")
            or payload.get("msg")
            or ""
        ).strip()
    if not detail:
        try:
            detail = str(response.text or "").strip()[:200]
        except Exception:  # noqa: BLE001 - 读不到正文就只用状态码
            detail = ""
    base = f"{label}授权服务返回 HTTP {response.status_code}"
    return f"{base}：{detail}" if detail else base


async def _get_json(url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """GET 一个 JSON 接口（企业微信扫码创建用）。"""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise CredentialRegistrationError("企业微信授权服务连接失败，请稍后重试") from exc

    payload: Any = None
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if response.status_code >= 400:
        raise CredentialRegistrationError(
            _http_error_message("企业微信", response, payload)
        )
    if payload is None:
        raise CredentialRegistrationError("企业微信授权服务返回了无法识别的内容")
    return payload if isinstance(payload, dict) else {}


async def _post_form(
    url: str, body: dict[str, Any], *, allow_http_error: bool = False
) -> dict[str, Any]:
    """以表单方式调用飞书注册接口。

    `allow_http_error=True` 时，4xx 的响应体交给调用方自己判断——飞书把
    「用户还没扫码」（authorization_pending）也用 HTTP 400 返回，轮询必须
    读到这个 body 才知道该继续等待。
    """
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(url, data=body)
    except httpx.HTTPError as exc:
        raise CredentialRegistrationError("飞书授权服务连接失败，请稍后重试") from exc

    payload: Any = None
    try:
        payload = response.json()
    except ValueError:
        payload = None

    if response.status_code >= 400 and not allow_http_error:
        raise CredentialRegistrationError(_http_error_message("飞书", response, payload))

    if payload is None:
        if response.status_code >= 400:
            # 交给调用方判断；这里没有结构化错误可读。
            return {}
        raise CredentialRegistrationError("飞书授权服务返回了无法识别的内容")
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


async def create_wecom_session(
    *, tenant_id: int, app_id: int, user_id: int
) -> dict[str, Any]:
    """企业微信智能机器人：扫码授权后自动创建机器人并回填 Bot ID / Secret。"""
    try:
        async with _redis_client() as client:
            await client.ping()
            payload = await _get_json(
                _WECOM_QR_GENERATE, {"source": _source(), "plat": 0}
            )
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            scode = str(data.get("scode") or "").strip()
            auth_url = str(data.get("auth_url") or "").strip()
            if not scode or not auth_url:
                raise CredentialRegistrationError(
                    str(payload.get("errmsg") or "企业微信没有返回二维码")
                )
            ttl = min(_WECOM_QR_TTL_SECONDS, _ttl())
            state = {
                "platform": PLATFORM_WECOM_BOT,
                "tenant_id": int(tenant_id),
                "app_id": int(app_id),
                "user_id": int(user_id),
                "status": "waiting",
                # auth_url 就是二维码内容，前端直接渲染
                "qr_url": auth_url,
                "expire_at": int(time.time()) + ttl,
                "scode": scode,
                "interval": _WECOM_QR_INTERVAL_SECONDS,
                "credentials_encrypted": None,
                "error": None,
            }
            return await _store_new_session(
                client,
                tenant_id=tenant_id,
                app_id=app_id,
                user_id=user_id,
                platform=PLATFORM_WECOM_BOT,
                state=state,
            )
    except CredentialSessionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CredentialSessionUnavailable(
            "扫码创建暂不可用，请手动填写 Bot ID / Secret"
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
    # 飞书用 HTTP 400 + error=authorization_pending 表示「还没扫码」，
    # 必须让 4xx 的响应体透出来，否则正常等待会被当成致命错误。
    payload = await _post_form(
        domain,
        {"action": "poll", "device_code": state.get("device_code")},
        allow_http_error=True,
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
        # 把当前间隔带回去，前端据此调整下一次轮询的节奏。
        return {"status": "waiting", "interval": state.get("interval")}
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


async def _poll_wecom(state: dict[str, Any]) -> dict[str, Any]:
    payload = await _get_json(_WECOM_QR_QUERY, {"scode": state.get("scode")})
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    status = str(data.get("status") or "")
    if status == "success":
        info = data.get("bot_info") if isinstance(data.get("bot_info"), dict) else {}
        bot_id = str(info.get("botid") or "").strip()
        secret = str(info.get("secret") or "").strip()
        if not bot_id or not secret:
            return {"status": "error", "error": "扫码成功但企业微信没有返回机器人凭据"}
        # 状态接口的契约是 client_id/client_secret（与钉钉/飞书共用），
        # 前端拿到后回填成 Bot ID / Secret。
        return {
            "status": "success",
            "credentials": {"client_id": bot_id, "client_secret": secret},
        }
    if status in ("expired", "fail", "failed"):
        return {"status": "error", "error": "二维码已过期，请重新生成"}
    return {"status": "waiting", "interval": state.get("interval")}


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
                if platform == PLATFORM_DINGTALK:
                    result = await _poll_dingtalk(state)
                elif platform == PLATFORM_WECOM_BOT:
                    result = await _poll_wecom(state)
                else:
                    result = await _poll_feishu(state)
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
        # 平台建议的轮询间隔（秒）；前端据此调整节奏，未提供时用默认值。
        "interval": state.get("interval"),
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
