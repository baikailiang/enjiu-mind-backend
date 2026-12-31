"""通用连接器市场接口。

读：所有登录用户，按租户可见性收口；
写：组织管理员发布租户连接器；平台公共连接器只有平台超管可发布。
OAuth：start / attempt 查询 / refresh / revoke 需要登录并按租户+用户隔离；
callback 不挂登录态（由 state + PKCE 保证单次性），挂在运行面。
"""

from __future__ import annotations

import re
from typing import Annotated, Iterator

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, PermissionDep, get_db
from app.schemas.connector_market import (
    ConnectorInstallOut,
    ConnectorInstallReportRequest,
    ConnectorMarketConfigOut,
    ConnectorMarketDetailOut,
    ConnectorMarketListOut,
    ConnectorMarketPublishOut,
    ConnectorOAuthAttemptOut,
    ConnectorOAuthRefreshOut,
    ConnectorOAuthRefreshRequest,
    ConnectorOAuthRevokeOut,
    ConnectorOAuthRevokeRequest,
    ConnectorOAuthStartOut,
    ConnectorOAuthStartRequest,
)
from app.services import connector_market_service as svc, school_pool_sync
from app.services import connector_oauth_service as oauth
from app.services.connector_market_service import MAX_PACKAGE, ConnectorMarketError

router = APIRouter(prefix="/connector-market", tags=["连接器市场"])
callback_router = APIRouter(prefix="/connector-market", tags=["连接器市场授权回调"])
Db = Annotated[Session, Depends(get_db)]
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{2,48}$")


def _slug(value: str) -> str:
    text = (value or "").strip()
    if not SLUG_RE.fullmatch(text) or text.endswith("-"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="连接器标识无效")
    return text


def _http(exc: ConnectorMarketError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("", response_model=ConnectorMarketListOut, summary="连接器市场目录")
def list_items(
    db: Db,
    ctx: PermissionDep,
    q: str = Query(default="", max_length=100),
    category: str = Query(default="", max_length=40),
    sort: str = Query(default="updated"),
    page: int = Query(default=1, ge=1, le=1000),
    page_size: int = Query(default=20, ge=1, le=50),
) -> ConnectorMarketListOut:
    school_pool_sync.ensure_synced(db)
    return ConnectorMarketListOut(**svc.list_items(
        db, ctx, q=q, category=category, sort=sort, page=page, page_size=page_size
    ))


# 静态路径必须在 /items/{slug} 之前声明
@router.get("/config", response_model=ConnectorMarketConfigOut, summary="连接器市场配置")
def market_config(db: Db, ctx: PermissionDep) -> ConnectorMarketConfigOut:
    return ConnectorMarketConfigOut(**svc.get_config(db, ctx))


@router.post("/publish", response_model=ConnectorMarketPublishOut,
             status_code=status.HTTP_201_CREATED, summary="发布连接器包（组织管理员）")
def publish(
    db: Db,
    ctx: OrgAdminDep,
    package: Annotated[UploadFile, File(description="连接器 ZIP（根目录需含 plugin.json + mcp.json）")],
    changelog: Annotated[str, Form(max_length=2000)] = "",
    visibility: Annotated[str, Form()] = "tenant",
    category: Annotated[str, Form(max_length=40)] = "",
    display_name: Annotated[str, Form(max_length=120)] = "",
    publisher_name: Annotated[str, Form(max_length=80)] = "",
    slug: Annotated[str, Form(max_length=64)] = "",
    version: Annotated[str, Form(max_length=32)] = "",
) -> ConnectorMarketPublishOut:
    data = package.file.read(MAX_PACKAGE + 1)
    if len(data) > MAX_PACKAGE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"连接器包不能超过 {MAX_PACKAGE // 1024 // 1024} MiB",
        )
    try:
        result = svc.publish(
            db, ctx, data,
            changelog=changelog,
            visibility=visibility,
            category=category,
            display_name=display_name,
            publisher_name=publisher_name,
            slug=slug,
            version=version,
        )
    except ConnectorMarketError as exc:
        raise _http(exc) from exc
    return ConnectorMarketPublishOut(**result)


@router.get("/items/{slug}", response_model=ConnectorMarketDetailOut, summary="连接器详情与版本")
def item_detail(slug: str, db: Db, ctx: PermissionDep) -> ConnectorMarketDetailOut:
    try:
        return ConnectorMarketDetailOut(**svc.get_item_detail(db, ctx, _slug(slug)))
    except ConnectorMarketError as exc:
        raise _http(exc) from exc


@router.get("/bundles/{slug}/download", summary="下载连接器 ZIP")
def download(
    slug: str,
    db: Db,
    ctx: PermissionDep,
    version: str = Query(default="", max_length=32),
):
    try:
        target, handle = svc.download(db, ctx, _slug(slug), version)
    except ConnectorMarketError as exc:
        raise _http(exc) from exc

    def chunks() -> Iterator[bytes]:
        try:
            while True:
                block = handle.read(64 * 1024)
                if not block:
                    break
                yield block
        finally:
            handle.close()

    filename = f"{slug}-{target.semver}.zip"
    return StreamingResponse(
        chunks(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/items/{slug}/install-report", response_model=ConnectorInstallOut,
             summary="上报安装/卸载")
def install_report(
    slug: str,
    body: ConnectorInstallReportRequest,
    db: Db,
    ctx: PermissionDep,
) -> ConnectorInstallOut:
    try:
        return ConnectorInstallOut(**svc.record_install(
            db, ctx, _slug(slug), body.version, body.device_id, uninstall=body.uninstall
        ))
    except ConnectorMarketError as exc:
        raise _http(exc) from exc


# ── OAuth broker ───────────────────────────────────────────────────────────


@router.post("/oauth/start", response_model=ConnectorOAuthStartOut, summary="发起连接器 OAuth 授权")
def oauth_start(
    body: ConnectorOAuthStartRequest,
    db: Db,
    ctx: PermissionDep,
) -> ConnectorOAuthStartOut:
    try:
        return ConnectorOAuthStartOut(**oauth.start(db, ctx, _slug(body.slug)))
    except ConnectorMarketError as exc:
        raise _http(exc) from exc


@router.get("/oauth/attempts/{attempt_id}", response_model=ConnectorOAuthAttemptOut,
            summary="轮询 OAuth 授权结果")
def oauth_attempt(
    attempt_id: str,
    db: Db,
    ctx: PermissionDep,
) -> ConnectorOAuthAttemptOut:
    try:
        return ConnectorOAuthAttemptOut(**oauth.attempt_status(db, ctx, attempt_id))
    except ConnectorMarketError as exc:
        raise _http(exc) from exc


@router.post("/oauth/refresh", response_model=ConnectorOAuthRefreshOut,
             summary="刷新连接器 access token")
def oauth_refresh(
    body: ConnectorOAuthRefreshRequest,
    db: Db,
    ctx: PermissionDep,
) -> ConnectorOAuthRefreshOut:
    try:
        return ConnectorOAuthRefreshOut(**oauth.refresh(db, ctx, _slug(body.slug)))
    except ConnectorMarketError as exc:
        raise _http(exc) from exc


@router.post("/oauth/revoke", response_model=ConnectorOAuthRevokeOut,
             summary="撤销连接器授权（同时清除本地绑定）")
def oauth_revoke(
    body: ConnectorOAuthRevokeRequest,
    db: Db,
    ctx: PermissionDep,
) -> ConnectorOAuthRevokeOut:
    try:
        return ConnectorOAuthRevokeOut(**oauth.revoke(db, ctx, _slug(body.slug)))
    except ConnectorMarketError as exc:
        raise _http(exc) from exc


@callback_router.get("/oauth/callback", response_class=PlainTextResponse, include_in_schema=False)
def oauth_callback(
    db: Db,
    state: str = Query(default="", max_length=200),
    code: str = Query(default="", max_length=2048),
    error: str = Query(default="", max_length=120),
) -> PlainTextResponse:
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    try:
        message, status_code = oauth.callback(db, state=state, code=code, error=error)
    except ConnectorMarketError as exc:
        message, status_code = exc.message, exc.status
    return PlainTextResponse(message, status_code=status_code, headers=headers)
