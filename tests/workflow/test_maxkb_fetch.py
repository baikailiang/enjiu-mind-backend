"""MaxKB 只读拉取的参数校验与登录态缓存（不发起真实网络请求）。"""
from __future__ import annotations

import pytest

import app.services.maxkb_fetch_service as fetch_service
from app.services.maxkb_fetch_service import MaxKBFetchError, extract_app_id, resolve_base_url

APP_ID = "01a04b10-15fe-79c2-af88-1912c4631991"
APP_URL = f"https://ai.ejkj.top/admin/application/workspace/{APP_ID}/workflow"


def test_extract_app_id_from_url():
    assert extract_app_id(APP_URL) == APP_ID
    assert extract_app_id("直接传 id 01a04b10-18f8-7aa2-b2b2-ec386346fc5a") == "01a04b10-18f8-7aa2-b2b2-ec386346fc5a"
    with pytest.raises(MaxKBFetchError):
        extract_app_id("https://ai.ejkj.top/admin/application")


def test_base_url_must_be_https_and_allowed_host():
    assert resolve_base_url(None) == "https://ai.ejkj.top"
    assert resolve_base_url("https://ai.ejkj.top/") == "https://ai.ejkj.top"
    with pytest.raises(MaxKBFetchError):
        resolve_base_url("http://ai.ejkj.top")
    with pytest.raises(MaxKBFetchError):
        resolve_base_url("https://evil.example.com")


def _empty_app():
    return {"code": 200, "data": {"id": APP_ID, "name": "应用", "work_flow": {"nodes": [], "edges": []}}}


def test_login_state_is_reused_across_migrations(monkeypatch):
    fetch_service.clear_token_cache()
    calls: list[tuple[str, str, str]] = []

    def fake_request(method: str, url: str, *, body=None, token=None) -> dict:
        calls.append((method, url, token or ""))
        if url.endswith("/user/login"):
            return {"code": 200, "data": {"token": "cached-token"}}
        return _empty_app()

    monkeypatch.setattr(fetch_service, "_request", fake_request)
    fetch_service.fetch_maxkb_snapshot(APP_URL, username="admin", password="pw")
    # 第二次不再提供密码，应直接复用登录态，不再调用登录接口
    fetch_service.fetch_maxkb_snapshot(APP_URL, username="admin")
    logins = [call for call in calls if call[1].endswith("/user/login")]
    assert len(logins) == 1
    app_gets = [call for call in calls if f"/application/{APP_ID}" in call[1]]
    assert all(token == "cached-token" for _, _, token in app_gets)


def test_expired_token_relogins_once(monkeypatch):
    fetch_service.clear_token_cache()
    calls: list[tuple[str, str, str]] = []

    def fake_request(method: str, url: str, *, body=None, token=None) -> dict:
        calls.append((method, url, token or ""))
        if url.endswith("/user/login"):
            return {"code": 200, "data": {"token": "fresh-token"}}
        if f"/application/{APP_ID}" in url and token == "stale-token":
            error = MaxKBFetchError("token 过期")
            error.status = 401
            raise error
        return _empty_app()

    monkeypatch.setattr(fetch_service, "_request", fake_request)
    fetch_service._store_token("https://ai.ejkj.top", "admin", "stale-token")
    snapshot = fetch_service.fetch_maxkb_snapshot(APP_URL, username="admin", password="pw")
    assert snapshot["data"]["id"] == APP_ID
    logins = [call for call in calls if call[1].endswith("/user/login")]
    assert len(logins) == 1
    app_gets = [call for call in calls if f"/application/{APP_ID}" in call[1]]
    assert [token for _, _, token in app_gets] == ["stale-token", "fresh-token"]
