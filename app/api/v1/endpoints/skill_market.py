"""技能市场接口（SKILL.md 技能包，独立于业务技能包模块）。

读：所有登录用户，按租户可见性收口；
写：组织管理员发布租户技能；平台公共技能只有平台超管可发布。
"""

from __future__ import annotations

import re
from typing import Annotated, Iterator

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, PermissionDep, get_db
from app.schemas.skill_market import (
    SkillMarketConfigOut,
    SkillMarketDetailOut,
    SkillMarketInstallOut,
    SkillMarketInstallReportRequest,
    SkillMarketListOut,
    SkillMarketPublishOut,
)
from app.services import school_pool_sync, skill_market_service as svc
from app.services.skill_market_service import MAX_PACKAGE, SkillMarketError

router = APIRouter(prefix="/skill-market", tags=["技能市场"])
Db = Annotated[Session, Depends(get_db)]
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{2,48}$")


def _slug(value: str) -> str:
    text = (value or "").strip()
    if not SLUG_RE.fullmatch(text) or text.endswith("-"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="技能标识无效")
    return text


def _http(exc: SkillMarketError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("", response_model=SkillMarketListOut, summary="技能市场目录")
def list_items(
    db: Db,
    ctx: PermissionDep,
    q: str = Query(default="", max_length=100),
    category: str = Query(default="", max_length=40),
    sort: str = Query(default="updated"),
    page: int = Query(default=1, ge=1, le=1000),
    page_size: int = Query(default=20, ge=1, le=50),
) -> SkillMarketListOut:
    school_pool_sync.ensure_synced(db)
    return SkillMarketListOut(**svc.list_items(
        db, ctx, q=q, category=category, sort=sort, page=page, page_size=page_size
    ))


# 静态路径必须在 /items/{slug} 之前声明
@router.get("/config", response_model=SkillMarketConfigOut, summary="技能市场配置")
def market_config(db: Db, ctx: PermissionDep) -> SkillMarketConfigOut:
    return SkillMarketConfigOut(**svc.get_config(db, ctx))


@router.post("/publish", response_model=SkillMarketPublishOut,
             status_code=status.HTTP_201_CREATED, summary="发布技能包（组织管理员）")
def publish(
    db: Db,
    ctx: OrgAdminDep,
    package: Annotated[UploadFile, File(description="技能包 ZIP（根目录需含 SKILL.md）")],
    changelog: Annotated[str, Form(max_length=2000)] = "",
    visibility: Annotated[str, Form()] = "tenant",
    category: Annotated[str, Form(max_length=40)] = "",
    publisher_name: Annotated[str, Form(max_length=80)] = "",
    slug: Annotated[str, Form(max_length=64)] = "",
    version: Annotated[str, Form(max_length=32)] = "",
) -> SkillMarketPublishOut:
    data = package.file.read(MAX_PACKAGE + 1)
    if len(data) > MAX_PACKAGE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"技能包不能超过 {MAX_PACKAGE // 1024 // 1024} MiB",
        )
    try:
        result = svc.publish(
            db, ctx, data,
            changelog=changelog,
            visibility=visibility,
            category=category,
            publisher_name=publisher_name,
            slug=slug,
            version=version,
        )
    except SkillMarketError as exc:
        raise _http(exc) from exc
    return SkillMarketPublishOut(**result)


@router.get("/items/{slug}", response_model=SkillMarketDetailOut, summary="技能详情与版本")
def item_detail(slug: str, db: Db, ctx: PermissionDep) -> SkillMarketDetailOut:
    try:
        return SkillMarketDetailOut(**svc.get_item_detail(db, ctx, _slug(slug)))
    except SkillMarketError as exc:
        raise _http(exc) from exc


@router.get("/bundles/{slug}/download", summary="下载技能包 ZIP")
def download(
    slug: str,
    db: Db,
    ctx: PermissionDep,
    version: str = Query(default="", max_length=32),
):
    try:
        target, handle = svc.download(db, ctx, _slug(slug), version)
    except SkillMarketError as exc:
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


@router.post("/items/{slug}/install-report", response_model=SkillMarketInstallOut,
             summary="上报安装/卸载")
def install_report(
    slug: str,
    body: SkillMarketInstallReportRequest,
    db: Db,
    ctx: PermissionDep,
) -> SkillMarketInstallOut:
    try:
        return SkillMarketInstallOut(**svc.record_install(
            db, ctx, _slug(slug), body.version, body.device_id, uninstall=body.uninstall
        ))
    except SkillMarketError as exc:
        raise _http(exc) from exc
