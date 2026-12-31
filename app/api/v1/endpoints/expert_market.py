"""专家市场接口（独立模块，不复用技能包 / 知识广场 / 智能体定义）。

读：所有登录用户，按租户可见性收口；
写：组织管理员发布 / 下架；平台公共专家只有平台管理员可发布。
"""

from __future__ import annotations

import re
from typing import Annotated, Iterator

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import OrgAdminDep, PermissionDep, get_db
from app.schemas.expert_market import (
    ExpertEntitlementIn,
    ExpertEntitlementListOut,
    ExpertMarketAuthorizeIn,
    ExpertMarketAuthorizeOut,
    ExpertMarketDetailOut,
    ExpertMarketInstallOut,
    ExpertMarketInstallReportRequest,
    ExpertMarketItemOut,
    ExpertMarketListOut,
    ExpertMarketPublishOut,
    ExpertMarketRecommendationIn,
    ExpertMarketRecommendationListOut,
    ExpertMarketReviewActionIn,
    ExpertMarketReviewListOut,
    ExpertShareCodeIn,
    ExpertShareCodeOut,
    ExpertShareResolveOut,
)
from app.services import expert_market_service as svc, school_pool_sync
from app.services.expert_market_service import ExpertMarketError
from app.services.expert_package import MAX_ARCHIVE

router = APIRouter(prefix="/expert-market", tags=["专家市场"])
Db = Annotated[Session, Depends(get_db)]
BUNDLE_RE = re.compile(r"^[a-z][a-z0-9-]{2,48}$")


def _bundle(value: str) -> str:
    text = (value or "").strip()
    if not BUNDLE_RE.fullmatch(text) or text.endswith("-"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="专家 bundle 无效")
    return text


def _http(exc: ExpertMarketError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


@router.get("", response_model=ExpertMarketListOut, summary="专家市场目录")
def list_items(
    db: Db,
    ctx: PermissionDep,
    q: str = Query(default="", max_length=100),
    category: str = Query(default="", max_length=40),
    sort: str = Query(default="updated"),
    page: int = Query(default=1, ge=1, le=1000),
    page_size: int = Query(default=20, ge=1, le=50),
) -> ExpertMarketListOut:
    school_pool_sync.ensure_synced(db)
    return ExpertMarketListOut(**svc.list_items(
        db, ctx, q=q, category=category, sort=sort, page=page, page_size=page_size
    ))


# 静态路径必须在 /items/{bundle} 之前声明
@router.post("/publish", response_model=ExpertMarketPublishOut, status_code=status.HTTP_201_CREATED,
             summary="发布专家包（组织管理员）")
def publish(
    db: Db,
    ctx: OrgAdminDep,
    package: Annotated[UploadFile, File(description="enjiu-expert-1 tar.gz")],
    changelog: Annotated[str, Form(max_length=2000)] = "",
    visibility: Annotated[str, Form()] = "tenant",
    access_kind: Annotated[str, Form()] = "free",
    publisher_name: Annotated[str, Form(max_length=80)] = "",
) -> ExpertMarketPublishOut:
    data = package.file.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail="专家包不能超过 32 MiB")
    try:
        result = svc.publish(
            db, ctx, data,
            visibility=visibility,
            changelog=changelog,
            access_kind=access_kind,
            publisher_name=publisher_name,
        )
    except ExpertMarketError as exc:
        raise _http(exc) from exc
    return ExpertMarketPublishOut(**result)


@router.get("/items/{bundle}", response_model=ExpertMarketDetailOut, summary="专家详情与版本")
def item_detail(bundle: str, db: Db, ctx: PermissionDep) -> ExpertMarketDetailOut:
    try:
        return ExpertMarketDetailOut(**svc.get_item_detail(db, ctx, _bundle(bundle)))
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.post("/items/{bundle}/authorize", response_model=ExpertMarketAuthorizeOut,
             summary="召唤授权检查")
def authorize(
    bundle: str,
    db: Db,
    ctx: PermissionDep,
    body: ExpertMarketAuthorizeIn | None = None,
) -> ExpertMarketAuthorizeOut:
    try:
        return ExpertMarketAuthorizeOut(**svc.authorize(
            db, ctx, _bundle(bundle), body.device_id if body else ""
        ))
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.post("/items/{bundle}/install-report", response_model=ExpertMarketInstallOut,
             summary="上报安装/卸载")
def install_report(
    bundle: str,
    body: ExpertMarketInstallReportRequest,
    db: Db,
    ctx: PermissionDep,
) -> ExpertMarketInstallOut:
    try:
        return ExpertMarketInstallOut(**svc.record_install(
            db, ctx, _bundle(bundle), body.version, body.device_id, uninstall=body.uninstall
        ))
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.post("/items/{bundle}/disable", response_model=ExpertMarketItemOut,
             summary="下架专家（组织管理员）")
def disable(bundle: str, db: Db, ctx: OrgAdminDep) -> ExpertMarketItemOut:
    try:
        item = svc.disable_item(db, ctx, _bundle(bundle))
    except ExpertMarketError as exc:
        raise _http(exc) from exc
    return ExpertMarketItemOut(**item)


@router.get("/reviews", response_model=ExpertMarketReviewListOut, summary="待审核版本（管理员）")
def list_reviews(
    db: Db,
    ctx: OrgAdminDep,
    status_filter: str = Query(default="pending", alias="status"),
    page: int = Query(default=1, ge=1, le=1000),
    page_size: int = Query(default=20, ge=1, le=50),
) -> ExpertMarketReviewListOut:
    return ExpertMarketReviewListOut(**svc.list_reviews(
        db, ctx, status=status_filter, page=page, page_size=page_size
    ))


@router.post("/versions/{version_id}/approve", summary="审核通过版本")
def approve_version(
    version_id: int,
    body: ExpertMarketReviewActionIn,
    db: Db,
    ctx: OrgAdminDep,
) -> dict:
    try:
        return svc.approve_version(db, ctx, version_id, body.note)
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.post("/versions/{version_id}/reject", summary="驳回版本")
def reject_version(
    version_id: int,
    body: ExpertMarketReviewActionIn,
    db: Db,
    ctx: OrgAdminDep,
) -> dict:
    try:
        return svc.reject_version(db, ctx, version_id, body.note)
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.post("/share-codes", response_model=ExpertShareCodeOut, summary="生成分享码")
def create_share_code(body: ExpertShareCodeIn, db: Db, ctx: PermissionDep) -> ExpertShareCodeOut:
    try:
        return ExpertShareCodeOut(**svc.create_share_code(
            db, ctx, _bundle(body.bundle),
            version=body.version,
            expires_hours=body.expires_hours,
            max_uses=body.max_uses,
        ))
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.get("/share-codes/{code}", response_model=ExpertShareResolveOut, summary="解析分享码")
def resolve_share_code(code: str, db: Db, ctx: PermissionDep) -> ExpertShareResolveOut:
    try:
        return ExpertShareResolveOut(**svc.resolve_share_code(db, ctx, code))
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.get("/recommendations", response_model=ExpertMarketRecommendationListOut,
            summary="场景化推荐")
def recommendations(
    db: Db,
    ctx: PermissionDep,
    scenario: str = Query(default="", max_length=40),
    limit: int = Query(default=6, ge=1, le=20),
) -> ExpertMarketRecommendationListOut:
    return ExpertMarketRecommendationListOut(**svc.list_recommendations(
        db, ctx, scenario=scenario, limit=limit
    ))


@router.post("/recommendations", summary="设置推荐（管理员）")
def upsert_recommendation(body: ExpertMarketRecommendationIn, db: Db, ctx: OrgAdminDep) -> dict:
    try:
        return svc.upsert_recommendation(
            db, ctx, _bundle(body.bundle),
            scenario=body.scenario, priority=body.priority, note=body.note,
        )
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.delete("/recommendations/{recommendation_id}", summary="取消推荐（管理员）")
def delete_recommendation(recommendation_id: int, db: Db, ctx: OrgAdminDep) -> dict:
    try:
        return svc.delete_recommendation(db, ctx, recommendation_id)
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.get("/items/{bundle}/entitlements", response_model=ExpertEntitlementListOut,
            summary="查看授权记录（管理员）")
def list_entitlements(bundle: str, db: Db, ctx: OrgAdminDep) -> ExpertEntitlementListOut:
    try:
        return ExpertEntitlementListOut(**svc.list_entitlements(db, ctx, _bundle(bundle)))
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.post("/items/{bundle}/entitlements", summary="授予授权（管理员）")
def grant_entitlement(
    bundle: str,
    body: ExpertEntitlementIn,
    db: Db,
    ctx: OrgAdminDep,
) -> dict:
    try:
        return svc.grant_entitlement(
            db, ctx, _bundle(bundle),
            kind=body.kind, user_id=body.user_id,
            expires_at=body.expires_at, source=body.source,
        )
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.delete("/entitlements/{entitlement_id}", summary="撤销授权（管理员）")
def revoke_entitlement(entitlement_id: int, db: Db, ctx: OrgAdminDep) -> dict:
    try:
        return svc.revoke_entitlement(db, ctx, entitlement_id)
    except ExpertMarketError as exc:
        raise _http(exc) from exc


@router.get("/bundles/{bundle}/download", summary="下载专家包 tar.gz")
def download(
    bundle: str,
    db: Db,
    ctx: PermissionDep,
    version: str = Query(default="", max_length=32),
):
    try:
        target, handle = svc.download(db, ctx, _bundle(bundle), version)
    except ExpertMarketError as exc:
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

    filename = f"{bundle}-{target.semver}.tar.gz"
    return StreamingResponse(
        chunks(),
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )