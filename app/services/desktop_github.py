"""OAuth and bounded read-only API access for the configured GitHub App."""
import base64
import binascii
import re
from time import monotonic, time
from urllib.parse import quote

import httpx

from app.core.config import settings

API = "https://api.github.com"
WEB = "https://github.com"
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
VALID_SHA = re.compile(r"[0-9a-f]{40}")
MAX_BYTES = 48_000


class ProviderError(Exception):
    def __init__(self, code: str, status: int, message: str):
        super().__init__(message)
        self.code, self.status = code, status


class AlreadyRevoked(Exception):
    pass


def request(method: str, url: str, token: str = "", **options) -> httpx.Response:
    timeout = options.pop("timeout", 10)
    not_found_code = options.pop("not_found_code", "provider_permission")
    headers = {"Accept": "application/json"}
    if url.startswith(API + "/"):
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        response = httpx.request(method, url, headers=headers, timeout=timeout,
                                 follow_redirects=False, **options)
    except httpx.TimeoutException:
        raise ProviderError("provider_timeout", 504, "GitHub 请求超时，请重试") from None
    except httpx.RequestError:
        raise ProviderError("provider_unreachable", 502, "暂时无法访问 GitHub") from None
    if response.status_code == 401:
        raise ProviderError("provider_auth", 409, "GitHub 授权已失效")
    if response.status_code == 429 or (response.status_code == 403 and (
        response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers
    )):
        raise ProviderError("provider_throttled", 429, "GitHub 请求频率受限，请稍后重试")
    if response.status_code == 404:
        raise ProviderError(not_found_code, 404, "GitHub 资源不存在")
    if response.status_code == 403:
        raise ProviderError("provider_permission", 403, "GitHub 资源不可用或权限不足")
    if not response.is_success:
        raise ProviderError("provider_error", 502, "GitHub 返回异常，请稍后重试")
    return response


def payload(response: httpx.Response) -> dict:
    try:
        value = response.json()
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ProviderError("provider_error", 502, "GitHub 返回格式异常")
    return value


def exchange(**grant) -> dict:
    data = payload(request("POST", WEB + "/login/oauth/access_token", data={
        "client_id": settings.DESKTOP_GITHUB_CLIENT_ID,
        "client_secret": settings.DESKTOP_GITHUB_CLIENT_SECRET, **grant,
    }))
    if data.get("error") in {"bad_verification_code", "bad_refresh_token", "invalid_grant",
                            "expired_token", "token_expired"}:
        raise ProviderError("provider_auth", 409, "GitHub 授权已失效")
    expires, refresh_expires = data.get("expires_in"), data.get("refresh_token_expires_in")
    if not all(isinstance(data.get(key), str) and data[key] for key in ("access_token", "refresh_token")) or (
        type(expires) is not int or expires <= 0 or type(refresh_expires) is not int or refresh_expires <= 0
    ):
        raise ProviderError("provider_error", 502, "GitHub 未签发可刷新的授权，请检查 GitHub App 配置")
    now = int(time())
    return {"access": data["access_token"], "refresh": data["refresh_token"],
            "expires": now + expires, "refresh_expires": now + refresh_expires}


def account(token: str) -> str:
    login = payload(request("GET", API + "/user", token)).get("login")
    if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", login):
        raise ProviderError("provider_error", 502, "GitHub 返回的账号无效")
    return login


def repositories(token: str) -> list[str]:
    deadline = monotonic() + 15

    def pages(path: str, key: str):
        for page in range(1, 6):
            budget = deadline - monotonic()
            if budget <= 0:
                raise ProviderError("provider_timeout", 504, "GitHub 仓库读取超时，请重试")
            response = request("GET", API + path, token, timeout=min(budget, 6),
                               params={"page": page, "per_page": 100})
            items = payload(response).get(key)
            if not isinstance(items, list):
                raise ProviderError("provider_error", 502, "GitHub 返回的仓库清单异常")
            yield from (item for item in items if isinstance(item, dict))
            if 'rel="next"' not in response.headers.get("link", ""):
                break

    names = set()
    for installation in pages("/user/installations", "installations"):
        installation_id = installation.get("id")
        if type(installation_id) is not int or installation.get("suspended_at"):
            continue
        for repo in pages(f"/user/installations/{installation_id}/repositories", "repositories"):
            name = repo.get("full_name")
            if isinstance(name, str) and REPOSITORY.fullmatch(name) and name.split("/")[1] not in {".", ".."}:
                names.add(name)
        if len(names) >= 500:
            break
    return sorted(names, key=str.casefold)[:500]


def readme(token: str, repository: str) -> dict:
    if repository not in repositories(token):
        raise ProviderError("provider_permission", 403, "该仓库未授予应用访问权限")
    data = payload(request("GET", API + f"/repos/{repository}/readme", token))
    path, sha = data.get("path"), data.get("sha")
    if not isinstance(path, str) or len(path) > 512 or not isinstance(sha, str) or not VALID_SHA.fullmatch(sha):
        raise ProviderError("provider_error", 502, "GitHub 返回的资料信息异常")
    if type(data.get("size")) is not int or not 0 <= data["size"] <= MAX_BYTES:
        raise ProviderError("document_too_large", 422, "该 README 超过 48 KB，请选择其他仓库")
    return {"repository": repository, "path": path, "version": sha}


def read_document(token: str, source: dict) -> dict:
    repository, sha = source["repository"], source["version"]
    if repository not in repositories(token):
        raise ProviderError("provider_permission", 403, "该仓库的访问权限已变化")
    data = payload(request("GET", API + f"/repos/{repository}/git/blobs/{sha}", token))
    content = data.get("content")
    if data.get("sha") != sha or data.get("encoding") != "base64" or not isinstance(content, str) or len(content) > MAX_BYTES * 2:
        raise ProviderError("provider_error", 502, "GitHub 返回的资料内容异常")
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
        text = raw.decode("utf-8")
    except (binascii.Error, ValueError):
        raise ProviderError("invalid_document", 422, "该 README 不是 UTF-8 文本") from None
    if len(raw) > MAX_BYTES:
        raise ProviderError("document_too_large", 422, "该 README 超过 48 KB")
    return {**source, "text": text, "observedAt": int(time())}


def revoke(token: str) -> None:
    client_id = quote(settings.DESKTOP_GITHUB_CLIENT_ID, safe="")
    try:
        request("DELETE", API + f"/applications/{client_id}/token", json={"access_token": token},
                auth=(settings.DESKTOP_GITHUB_CLIENT_ID, settings.DESKTOP_GITHUB_CLIENT_SECRET),
                not_found_code="token_not_found")
    except ProviderError as exc:
        if exc.code == "token_not_found":
            raise AlreadyRevoked() from None
        raise