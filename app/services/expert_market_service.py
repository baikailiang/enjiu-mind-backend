"""专家市场服务：目录、发布、下载、授权门禁与安装记录。

与技能包 / 知识广场 / 智能体定义完全隔离：独立表、独立存储前缀、独立 API。
"""

from __future__ import annotations

import json
import secrets
import string
from datetime import datetime, timedelta, timezone
from typing import Any, BinaryIO, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.services.school_market_access import pool_dedupe, require_direct_publish, require_if_managed, visible
from app.models.expert_market import (
    ACCESS_FREE,
    ACCESS_KIND_VALUES,
    ACCESS_PAID,
    ACCESS_SUBSCRIPTION,
    ACCESS_TENANT,
    ITEM_STATUS_DISABLED,
    ITEM_STATUS_DRAFT,
    ITEM_STATUS_PUBLISHED,
    VISIBILITY_PUBLIC,
    VISIBILITY_TENANT,
    ExpertMarketEntitlement,
    ExpertMarketInstall,
    ExpertMarketItem,
    ExpertMarketRecommendation,
    ExpertMarketVersion,
    ExpertShareCode,
)
from app.services import expert_package
from app.services.expert_package import ExpertPackage, ExpertPackageError
from app.services.permission_service import PermissionContext
from app.services.storage import get_storage


class ExpertMarketError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _fail(code: str, message: str, status: int = 400) -> None:
    raise ExpertMarketError(code, message, status)


def _tags(item: ExpertMarketItem) -> list[str]:
    try:
        value = json.loads(item.tags_json or "[]")
        return [str(tag) for tag in value] if isinstance(value, list) else []
    except Exception:  # noqa: BLE001
        return []


def _access_kind(item: ExpertMarketItem) -> str:
    try:
        value = json.loads(item.access_policy_json or "{}")
    except Exception:  # noqa: BLE001
        value = {}
    kind = value.get("kind") if isinstance(value, dict) else None
    return kind if kind in ACCESS_KIND_VALUES else ACCESS_FREE


def _version_key(value: str) -> tuple[int, int, int]:
    parts = value.split(".")
    numbers: list[int] = []
    for part in parts[:3]:
        try:
            numbers.append(int(part))
        except ValueError:
            numbers.append(0)
    while len(numbers) < 3:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2]


def _version_out(version: ExpertMarketVersion) -> dict[str, Any]:
    try:
        plugin = json.loads(version.plugin_json or "{}")
    except Exception:  # noqa: BLE001
        plugin = {}
    permissions = plugin.get("permissions") or {}
    skills = plugin.get("skills") or []
    return {
        "id": version.id,
        "semver": version.semver,
        "status": version.status,
        "sha256": version.sha256,
        "fingerprint": version.fingerprint,
        "size": version.size,
        "file_count": version.file_count,
        "prompt_chars": version.prompt_chars,
        "changelog": version.changelog,
        "published_at": version.published_at,
        "permissions": {
            "tools": list(permissions.get("tools") or []),
            "connectors": list(permissions.get("connectors") or []),
            "limits": permissions.get("limits") or {},
        },
        "skills": [
            {
                "id": str(skill.get("id") if isinstance(skill, dict) else skill),
                "name": str(skill.get("name") if isinstance(skill, dict) else ""),
            }
            for skill in skills
        ],
    }


def _item_out(
    item: ExpertMarketItem,
    latest: Optional[ExpertMarketVersion],
    *,
    version_count: int = 0,
) -> dict[str, Any]:
    return {
        "id": item.id,
        "bundle": item.bundle,
        "display_name": item.display_name,
        "profession": item.profession,
        "description": item.description,
        "category": item.category,
        "tags": _tags(item),
        "resource_id": item.resource_id,
        "visibility": item.visibility,
        "status": item.status,
        "access_kind": _access_kind(item),
        "latest_version": latest.semver if latest else "",
        "version_count": version_count,
        "install_count": item.install_count,
        "publisher_name": item.publisher_name,
        "source": "pool" if getattr(item, "origin_kind", "local") == "pool" else "local",
        "source_school_code": getattr(item, "source_school_code", ""),
        "source_school_name": getattr(item, "source_school_name", ""),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _visible_items(ctx: PermissionContext):
    return or_(
        ExpertMarketItem.tenant_id == ctx.tenant_id,
        ExpertMarketItem.tenant_id.is_(None),
    )


def _get_item(
    db: Session,
    ctx: PermissionContext,
    bundle: str,
    *,
    include_disabled: bool = False,
) -> ExpertMarketItem:
    require_if_managed(db, ctx, "expert", bundle)
    stmt = select(ExpertMarketItem).where(
        ExpertMarketItem.bundle == bundle,
        _visible_items(ctx),
    )
    if not include_disabled:
        stmt = stmt.where(ExpertMarketItem.status == ITEM_STATUS_PUBLISHED)
    rows = list(db.scalars(stmt))
    if not rows:
        _fail("EXPERT_NOT_FOUND", "专家不存在或已下架", 404)
    rows.sort(key=lambda row: (row.tenant_id is not None, row.updated_at), reverse=True)
    return rows[0]


def _latest_version(db: Session, item: ExpertMarketItem) -> Optional[ExpertMarketVersion]:
    if item.latest_version_id:
        version = db.get(ExpertMarketVersion, item.latest_version_id)
        if version is not None and version.status == "published":
            return version
    return db.scalars(
        select(ExpertMarketVersion)
        .where(
            ExpertMarketVersion.item_id == item.id,
            ExpertMarketVersion.status == "published",
        )
        .order_by(ExpertMarketVersion.id.desc())
        .limit(1)
    ).first()


def list_items(
    db: Session,
    ctx: PermissionContext,
    *,
    q: str = "",
    category: str = "",
    sort: str = "updated",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    base = select(ExpertMarketItem).where(
        ExpertMarketItem.status == ITEM_STATUS_PUBLISHED,
        _visible_items(ctx),
        pool_dedupe(ExpertMarketItem),
        visible(ctx, "expert", ExpertMarketItem.bundle),
    )
    category_expr = func.coalesce(
        func.nullif(ExpertMarketItem.category, ""),
        ExpertMarketItem.profession,
    )
    category_rows = db.scalars(
        select(category_expr).where(
            ExpertMarketItem.status == ITEM_STATUS_PUBLISHED,
            _visible_items(ctx),
            pool_dedupe(ExpertMarketItem),
            visible(ctx, "expert", ExpertMarketItem.bundle),
        )
    ).all()
    categories = sorted({
        str(value).strip() for value in category_rows
        if value and str(value).strip()
    })
    stmt = base
    keyword = q.strip()
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(
            or_(
                ExpertMarketItem.display_name.like(like),
                ExpertMarketItem.profession.like(like),
                ExpertMarketItem.category.like(like),
                ExpertMarketItem.bundle.like(like),
            )
        )
    if category.strip():
        stmt = stmt.where(category_expr == category.strip())
    if sort == "installs":
        stmt = stmt.order_by(ExpertMarketItem.install_count.desc(), ExpertMarketItem.id.desc())
    elif sort == "name":
        stmt = stmt.order_by(ExpertMarketItem.display_name.asc())
    else:
        stmt = stmt.order_by(ExpertMarketItem.updated_at.desc(), ExpertMarketItem.id.desc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = list(db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)))
    versions: dict[int, ExpertMarketVersion] = {}
    counts: dict[int, int] = {}
    ids = [item.id for item in items]
    if ids:
        for version in db.scalars(
            select(ExpertMarketVersion)
            .where(
                ExpertMarketVersion.item_id.in_(ids),
                ExpertMarketVersion.status == "published",
            )
            .order_by(ExpertMarketVersion.id.desc())
        ):
            versions.setdefault(version.item_id, version)
            counts[version.item_id] = counts.get(version.item_id, 0) + 1
    return {
        "items": [
            _item_out(item, versions.get(item.id), version_count=counts.get(item.id, 0))
            for item in items
        ],
        "total": int(total),
        "page": page,
        "page_size": page_size,
        "categories": categories,
    }


def get_item_detail(db: Session, ctx: PermissionContext, bundle: str) -> dict[str, Any]:
    item = _get_item(db, ctx, bundle)
    versions = list(
        db.scalars(
            select(ExpertMarketVersion).where(
                ExpertMarketVersion.item_id == item.id,
                ExpertMarketVersion.status == "published",
            )
        )
    )
    versions.sort(key=lambda version: _version_key(version.semver), reverse=True)
    latest = versions[0] if versions else None
    payload = _item_out(item, latest, version_count=len(versions))
    payload["versions"] = [_version_out(version) for version in versions]
    payload["access"] = authorize(db, ctx, bundle)
    return payload


def _storage_key(item: ExpertMarketItem, package: ExpertPackage) -> str:
    scope = "platform" if item.tenant_id is None else f"tenants/{item.tenant_id}"
    return f"expert_market/{scope}/{item.bundle}/{package.semver}.tar.gz"


def publish(
    db: Session,
    ctx: PermissionContext,
    data: bytes,
    *,
    visibility: str = VISIBILITY_TENANT,
    changelog: str = "",
    access_kind: str = ACCESS_FREE,
    publisher_name: str = "",
    managed: bool = False,
) -> dict[str, Any]:
    try:
        package = expert_package.parse_expert_package(data)
    except ExpertPackageError as exc:
        _fail(exc.code, exc.message)

    require_direct_publish(package.bundle, managed)

    if visibility not in (VISIBILITY_TENANT, VISIBILITY_PUBLIC):
        _fail("EXPERT_BAD_VISIBILITY", "visibility 只能是 tenant / public")
    if visibility == VISIBILITY_PUBLIC:
        _fail("EXPERT_FORBIDDEN", "公共专家市场已下线，只支持本组织可见", 403)
    if access_kind not in ACCESS_KIND_VALUES:
        _fail("EXPERT_BAD_ACCESS", "access_kind 无效")

    tenant_id = None if visibility == VISIBILITY_PUBLIC else ctx.tenant_id
    review = False  # 学校端自管市场：发布即生效，无平台审核
    stmt = select(ExpertMarketItem).where(ExpertMarketItem.bundle == package.bundle)
    stmt = stmt.where(
        ExpertMarketItem.tenant_id.is_(None)
        if tenant_id is None
        else ExpertMarketItem.tenant_id == tenant_id
    )
    item = db.scalars(stmt).first()
    created = item is None
    if item is None:
        item = ExpertMarketItem(
            tenant_id=tenant_id,
            bundle=package.bundle,
            visibility=visibility,
            status=ITEM_STATUS_DRAFT if review else ITEM_STATUS_PUBLISHED,
            created_by=ctx.user_id,
        )
        db.add(item)
        db.flush()

    existing = db.scalars(
        select(ExpertMarketVersion).where(
            ExpertMarketVersion.item_id == item.id,
            ExpertMarketVersion.semver == package.semver,
        )
    ).first()
    if existing is not None:
        if existing.fingerprint == package.fingerprint:
            if existing.status == "rejected":
                existing.status = "pending" if review else "published"
                existing.review_note = ""
                existing.published_at = None if review else _now()
                db.flush() if managed else db.commit()
            return _publish_result(item, existing, created=False, repeated=True)
        _fail("EXPERT_VERSION_EXISTS", "同版本号已存在且内容不同，请提升版本号", 409)

    key = _storage_key(item, package)
    stored = get_storage().save_bytes(key, data, content_type="application/gzip")
    version = ExpertMarketVersion(
        item_id=item.id,
        semver=package.semver,
        storage_key=stored.key,
        sha256=package.sha256,
        fingerprint=package.fingerprint,
        size=package.size,
        file_count=package.file_count,
        prompt_chars=package.prompt_chars,
        plugin_json=json.dumps(package.plugin, ensure_ascii=False),
        agent_md=package.agent_md,
        status="pending" if review else "published",
        changelog=changelog.strip()[:2000],
        published_by=ctx.user_id,
        published_at=None if review else _now(),
    )
    db.add(version)
    db.flush()
    if not review or item.status == ITEM_STATUS_DRAFT:
        item.display_name = package.display_name
        category = (package.category or package.profession or "").strip()[:40]
        item.profession = category
        item.description = package.description
        item.category = category
        item.tags_json = json.dumps(package.tags, ensure_ascii=False)
        item.resource_id = package.resource_id or (item.resource_id or f"ex_{package.fingerprint[:16]}")
        item.visibility = visibility
        item.access_policy_json = json.dumps({"kind": access_kind}, ensure_ascii=False)
        item.publisher_id = item.publisher_id or ctx.user_id
        item.publisher_name = publisher_name.strip()[:80] or item.publisher_name
    if not review:
        item.status = ITEM_STATUS_PUBLISHED
        current = _latest_version(db, item)
        if current is None or _version_key(package.semver) >= _version_key(current.semver):
            item.latest_version_id = version.id
    item.updated_at = _now()
    db.flush() if managed else db.commit()
    db.refresh(item)
    db.refresh(version)
    return _publish_result(item, version, created=created, repeated=False)


def _publish_result(
    item: ExpertMarketItem,
    version: ExpertMarketVersion,
    *,
    created: bool,
    repeated: bool,
) -> dict[str, Any]:
    return {
        "item": _item_out(item, version, version_count=0),
        "version": _version_out(version),
        "created": created,
        "repeated": repeated,
    }


def _entitled(
    db: Session,
    ctx: PermissionContext,
    item: ExpertMarketItem,
    kind: str,
) -> Optional[ExpertMarketEntitlement]:
    if kind not in (ACCESS_SUBSCRIPTION, ACCESS_PAID):
        return None
    now = _now()
    stmt = select(ExpertMarketEntitlement).where(
        ExpertMarketEntitlement.item_id == item.id,
        ExpertMarketEntitlement.tenant_id == ctx.tenant_id,
        or_(
            ExpertMarketEntitlement.user_id.is_(None),
            ExpertMarketEntitlement.user_id == ctx.user_id,
        ),
        or_(
            ExpertMarketEntitlement.expires_at.is_(None),
            ExpertMarketEntitlement.expires_at > now,
        ),
    )
    return db.scalars(stmt.order_by(ExpertMarketEntitlement.id.desc())).first()


def authorize(
    db: Session,
    ctx: PermissionContext,
    bundle: str,
    device_id: str = "",
) -> dict[str, Any]:
    item = _get_item(db, ctx, bundle, include_disabled=True)
    kind = _access_kind(item)
    allowed = True
    reason = ""
    expires_at = _now() + timedelta(minutes=10)
    if item.status != ITEM_STATUS_PUBLISHED:
        # 已下架：只有上报过安装且未卸载的设备/用户可以继续使用。
        device = (device_id or "").strip()[:64]
        stmt = select(ExpertMarketInstall.id).where(
            ExpertMarketInstall.tenant_id == ctx.tenant_id,
            ExpertMarketInstall.user_id == ctx.user_id,
            ExpertMarketInstall.item_id == item.id,
            ExpertMarketInstall.status == "installed",
        )
        if device:
            stmt = stmt.where(ExpertMarketInstall.device_id == device)
        installed = db.scalars(stmt.limit(1)).first() is not None
        allowed = installed
        reason = "" if installed else "专家已下架，仅限已安装用户使用"
        if not installed:
            expires_at = _now() + timedelta(minutes=5)
    elif kind in (ACCESS_FREE, ACCESS_TENANT):
        allowed = True
    else:
        entitlement = _entitled(db, ctx, item, kind)
        allowed = entitlement is not None
        reason = "" if allowed else "需要订阅或授权后才能使用"
        if entitlement is not None and entitlement.expires_at is not None:
            expires_at = entitlement.expires_at
        elif not allowed:
            expires_at = _now() + timedelta(minutes=5)
    return {
        "bundle": item.bundle,
        "resource_id": item.resource_id,
        "access_kind": kind,
        "allowed": allowed,
        "reason": reason,
        "expires_at": expires_at,
        "checked_at": _now(),
    }


def download(
    db: Session,
    ctx: PermissionContext,
    bundle: str,
    version: str = "",
) -> tuple[ExpertMarketVersion, BinaryIO]:
    item = _get_item(db, ctx, bundle)
    stmt = select(ExpertMarketVersion).where(
        ExpertMarketVersion.item_id == item.id,
        ExpertMarketVersion.status == "published",
    )
    if version:
        stmt = stmt.where(ExpertMarketVersion.semver == version)
    else:
        latest = _latest_version(db, item)
        if latest is None:
            _fail("EXPERT_VERSION_NOT_FOUND", "专家还没有可用版本", 404)
        stmt = stmt.where(ExpertMarketVersion.id == latest.id)
    target = db.scalars(stmt).first()
    if target is None:
        _fail("EXPERT_VERSION_NOT_FOUND", "专家版本不存在", 404)
    try:
        handle = get_storage().open(target.storage_key)
    except Exception:  # noqa: BLE001
        _fail("EXPERT_STORAGE_UNAVAILABLE", "专家包暂时无法下载，请稍后重试", 503)
    return target, handle


def record_install(
    db: Session,
    ctx: PermissionContext,
    bundle: str,
    version: str,
    device_id: str,
    *,
    uninstall: bool = False,
) -> dict[str, Any]:
    item = _get_item(db, ctx, bundle, include_disabled=True)
    device = (device_id or "unknown")[:64]
    row = db.scalars(
        select(ExpertMarketInstall).where(
            ExpertMarketInstall.tenant_id == ctx.tenant_id,
            ExpertMarketInstall.user_id == ctx.user_id,
            ExpertMarketInstall.device_id == device,
            ExpertMarketInstall.item_id == item.id,
        )
    ).first()
    now = _now()
    if row is None:
        row = ExpertMarketInstall(
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            device_id=device,
            item_id=item.id,
            version=version[:32],
            status="uninstalled" if uninstall else "installed",
            installed_at=now,
            last_seen_at=now,
        )
        db.add(row)
        if not uninstall:
            item.install_count += 1
    else:
        was_installed = row.status != "uninstalled"
        row.version = version[:32]
        row.status = "uninstalled" if uninstall else "installed"
        row.last_seen_at = now
        if uninstall and was_installed:
            item.install_count = max(0, item.install_count - 1)
        elif not uninstall and not was_installed:
            item.install_count += 1
    db.commit()
    return {"bundle": item.bundle, "status": row.status, "version": row.version}


def disable_item(db: Session, ctx: PermissionContext, bundle: str) -> dict[str, Any]:
    require_direct_publish(bundle, False)
    item = _get_item(db, ctx, bundle, include_disabled=True)
    if getattr(item, "origin_kind", "local") == "pool":
        _fail("EXPERT_FORBIDDEN", "公共池能力由企业端公共池管理", 403)
    if item.tenant_id is not None and item.tenant_id != ctx.tenant_id:
        _fail("EXPERT_FORBIDDEN", "无权下架该专家", 403)
    item.status = ITEM_STATUS_DISABLED
    item.updated_at = _now()
    db.commit()
    db.refresh(item)
    return _item_out(item, _latest_version(db, item))


def _ensure_item_admin(ctx: PermissionContext, item: ExpertMarketItem) -> None:
    if item.tenant_id is not None and item.tenant_id == ctx.tenant_id:
        return
    _fail("EXPERT_FORBIDDEN", "无权管理该专家", 403)


def _apply_version_metadata(item: ExpertMarketItem, version: ExpertMarketVersion) -> None:
    try:
        plugin = json.loads(version.plugin_json or "{}")
    except Exception:  # noqa: BLE001
        plugin = {}
    item.display_name = str(plugin.get("displayName") or item.display_name or item.bundle)
    category = str(plugin.get("category") or plugin.get("profession") or "").strip()[:40]
    item.profession = category
    item.description = str(plugin.get("displayDescription") or "")
    item.category = category
    tags = plugin.get("tags") if isinstance(plugin.get("tags"), list) else []
    item.tags_json = json.dumps([str(tag) for tag in tags], ensure_ascii=False)
    if plugin.get("resourceId"):
        item.resource_id = str(plugin["resourceId"])


def list_reviews(
    db: Session,
    ctx: PermissionContext,
    *,
    status: str = "pending",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    stmt = (
        select(ExpertMarketVersion, ExpertMarketItem)
        .join(ExpertMarketItem, ExpertMarketItem.id == ExpertMarketVersion.item_id)
        .where(ExpertMarketVersion.status == status)
        .order_by(ExpertMarketVersion.id.desc())
    )
    stmt = stmt.where(ExpertMarketItem.tenant_id == ctx.tenant_id)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.execute(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    items = [
        {
            "bundle": item.bundle,
            "display_name": item.display_name,
            "tenant_id": item.tenant_id,
            "visibility": item.visibility,
            "item_status": item.status,
            "access_kind": _access_kind(item),
            "version": _version_out(version),
            "status": version.status,
            "changelog": version.changelog,
            "review_note": version.review_note,
            "submitted_by": version.published_by,
            "created_at": version.created_at,
        }
        for version, item in rows
    ]
    return {"items": items, "total": int(total), "page": page, "page_size": page_size}


def approve_version(
    db: Session,
    ctx: PermissionContext,
    version_id: int,
    note: str = "",
) -> dict[str, Any]:
    version = db.get(ExpertMarketVersion, version_id)
    if version is None:
        _fail("EXPERT_VERSION_NOT_FOUND", "专家版本不存在", 404)
    item = db.get(ExpertMarketItem, version.item_id)
    if item is None:
        _fail("EXPERT_NOT_FOUND", "专家不存在", 404)
    _ensure_item_admin(ctx, item)
    if version.status != "pending":
        _fail("EXPERT_VERSION_NOT_PENDING", "该版本不在待审核状态", 409)
    version.status = "published"
    version.published_at = _now()
    version.review_note = note.strip()[:2000]
    _apply_version_metadata(item, version)
    item.status = ITEM_STATUS_PUBLISHED
    current = _latest_version(db, item)
    if current is None or _version_key(version.semver) >= _version_key(current.semver):
        item.latest_version_id = version.id
    item.updated_at = _now()
    db.commit()
    db.refresh(item)
    db.refresh(version)
    return {"item": _item_out(item, version), "version": _version_out(version)}


def reject_version(
    db: Session,
    ctx: PermissionContext,
    version_id: int,
    note: str = "",
) -> dict[str, Any]:
    version = db.get(ExpertMarketVersion, version_id)
    if version is None:
        _fail("EXPERT_VERSION_NOT_FOUND", "专家版本不存在", 404)
    item = db.get(ExpertMarketItem, version.item_id)
    if item is None:
        _fail("EXPERT_NOT_FOUND", "专家不存在", 404)
    _ensure_item_admin(ctx, item)
    if version.status != "pending":
        _fail("EXPERT_VERSION_NOT_PENDING", "该版本不在待审核状态", 409)
    version.status = "rejected"
    version.review_note = note.strip()[:2000] or "未通过审核"
    item.updated_at = _now()
    db.commit()
    db.refresh(version)
    return {"bundle": item.bundle, "status": version.status, "review_note": version.review_note}


def create_share_code(
    db: Session,
    ctx: PermissionContext,
    bundle: str,
    *,
    version: str = "",
    expires_hours: int = 168,
    max_uses: Optional[int] = None,
) -> dict[str, Any]:
    item = _get_item(db, ctx, bundle)
    stmt = select(ExpertMarketVersion).where(
        ExpertMarketVersion.item_id == item.id,
        ExpertMarketVersion.status == "published",
    )
    if version:
        stmt = stmt.where(ExpertMarketVersion.semver == version)
    else:
        latest = _latest_version(db, item)
        if latest is None:
            _fail("EXPERT_VERSION_NOT_FOUND", "专家还没有可用版本", 404)
        stmt = stmt.where(ExpertMarketVersion.id == latest.id)
    target = db.scalars(stmt).first()
    if target is None:
        _fail("EXPERT_VERSION_NOT_FOUND", "专家版本不存在", 404)
    expires_at = _now() + timedelta(hours=max(1, min(720, int(expires_hours))))
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = ""
    for _ in range(8):
        candidate = "".join(secrets.choice(alphabet) for _ in range(8))
        if db.scalars(select(ExpertShareCode).where(ExpertShareCode.code == candidate)).first() is None:
            code = candidate
            break
    if not code:
        _fail("EXPERT_SHARE_CODE_FAILED", "生成分享码失败，请重试", 500)
    row = ExpertShareCode(
        code=code,
        item_id=item.id,
        version=target.semver,
        created_by=ctx.user_id,
        expires_at=expires_at,
        max_uses=max_uses,
    )
    db.add(row)
    db.commit()
    return {
        "code": code,
        "bundle": item.bundle,
        "version": target.semver,
        "expires_at": expires_at,
        "max_uses": max_uses,
        "link": "enjiu://expert/install?code=" + code,
    }


def resolve_share_code(
    db: Session,
    ctx: PermissionContext,
    code: str,
) -> dict[str, Any]:
    row = db.scalars(
        select(ExpertShareCode).where(ExpertShareCode.code == code.strip().upper())
    ).first()
    if row is None:
        _fail("EXPERT_SHARE_CODE_NOT_FOUND", "分享码不存在或已失效", 404)
    if row.expires_at is not None and row.expires_at <= _now():
        _fail("EXPERT_SHARE_CODE_EXPIRED", "分享码已过期", 410)
    if row.max_uses is not None and row.uses >= row.max_uses:
        _fail("EXPERT_SHARE_CODE_EXHAUSTED", "分享码使用次数已用完", 410)
    item = db.get(ExpertMarketItem, row.item_id)
    if item is None or item.status != ITEM_STATUS_PUBLISHED:
        _fail("EXPERT_NOT_FOUND", "专家不存在或已下架", 404)
    if item.tenant_id is not None and item.tenant_id != ctx.tenant_id:
        _fail("EXPERT_NOT_FOUND", "专家不存在", 404)
    version = db.scalars(
        select(ExpertMarketVersion).where(
            ExpertMarketVersion.item_id == item.id,
            ExpertMarketVersion.semver == row.version,
            ExpertMarketVersion.status == "published",
        )
    ).first()
    if version is None:
        _fail("EXPERT_VERSION_NOT_FOUND", "分享版本已不可用", 404)
    row.uses += 1
    db.commit()
    return {
        "code": row.code,
        "item": _item_out(item, version),
        "version": _version_out(version),
        "access": authorize(db, ctx, item.bundle),
    }


def list_recommendations(
    db: Session,
    ctx: PermissionContext,
    *,
    scenario: str = "",
    limit: int = 6,
) -> dict[str, Any]:
    stmt = (
        select(ExpertMarketRecommendation, ExpertMarketItem)
        .join(ExpertMarketItem, ExpertMarketItem.id == ExpertMarketRecommendation.item_id)
        .where(ExpertMarketItem.status == ITEM_STATUS_PUBLISHED, _visible_items(ctx))
        .order_by(ExpertMarketRecommendation.priority.desc(), ExpertMarketRecommendation.id.asc())
    )
    if scenario.strip():
        stmt = stmt.where(
            or_(
                ExpertMarketRecommendation.scenario == scenario.strip(),
                ExpertMarketRecommendation.scenario == "",
            )
        )
    rows = db.execute(stmt.limit(limit)).all()
    items: list[dict[str, Any]] = []
    for recommendation, item in rows:
        payload = _item_out(item, _latest_version(db, item))
        payload["reason"] = recommendation.note or "编辑推荐"
        payload["scenario"] = recommendation.scenario
        payload["recommendation_id"] = recommendation.id
        items.append(payload)
    if not items:
        for item in db.scalars(
            select(ExpertMarketItem)
            .where(ExpertMarketItem.status == ITEM_STATUS_PUBLISHED, _visible_items(ctx))
            .order_by(ExpertMarketItem.install_count.desc(), ExpertMarketItem.updated_at.desc())
            .limit(limit)
        ).all():
            payload = _item_out(item, _latest_version(db, item))
            payload["reason"] = "近期热门"
            payload["scenario"] = ""
            payload["recommendation_id"] = None
            items.append(payload)
    return {"items": items, "scenario": scenario}


def upsert_recommendation(
    db: Session,
    ctx: PermissionContext,
    bundle: str,
    *,
    scenario: str = "",
    priority: int = 0,
    note: str = "",
) -> dict[str, Any]:
    item = _get_item(db, ctx, bundle, include_disabled=True)
    _ensure_item_admin(ctx, item)
    row = db.scalars(
        select(ExpertMarketRecommendation).where(ExpertMarketRecommendation.item_id == item.id)
    ).first()
    if row is None:
        row = ExpertMarketRecommendation(item_id=item.id, created_by=ctx.user_id)
        db.add(row)
    row.scenario = scenario.strip()[:40]
    row.priority = max(0, min(9999, int(priority)))
    row.note = note.strip()[:200]
    db.commit()
    return {"id": row.id, "bundle": item.bundle, "scenario": row.scenario,
            "priority": row.priority, "note": row.note}


def delete_recommendation(db: Session, ctx: PermissionContext, recommendation_id: int) -> dict[str, Any]:
    row = db.get(ExpertMarketRecommendation, recommendation_id)
    if row is None:
        _fail("EXPERT_RECOMMENDATION_NOT_FOUND", "推荐不存在", 404)
    item = db.get(ExpertMarketItem, row.item_id)
    if item is not None:
        _ensure_item_admin(ctx, item)
    db.delete(row)
    db.commit()
    return {"deleted": True}


def list_entitlements(db: Session, ctx: PermissionContext, bundle: str) -> dict[str, Any]:
    item = _get_item(db, ctx, bundle, include_disabled=True)
    _ensure_item_admin(ctx, item)
    rows = db.scalars(
        select(ExpertMarketEntitlement)
        .where(ExpertMarketEntitlement.item_id == item.id)
        .order_by(ExpertMarketEntitlement.id.desc())
    ).all()
    return {
        "items": [
            {
                "id": row.id,
                "item_id": row.item_id,
                "tenant_id": row.tenant_id,
                "user_id": row.user_id,
                "kind": row.kind,
                "source": row.source,
                "granted_at": row.granted_at,
                "expires_at": row.expires_at,
            }
            for row in rows
        ]
    }


def grant_entitlement(
    db: Session,
    ctx: PermissionContext,
    bundle: str,
    *,
    kind: str,
    user_id: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    source: str = "",
) -> dict[str, Any]:
    if kind not in (ACCESS_SUBSCRIPTION, ACCESS_PAID, ACCESS_TENANT):
        _fail("EXPERT_BAD_ACCESS", "授权类型无效")
    item = _get_item(db, ctx, bundle, include_disabled=True)
    _ensure_item_admin(ctx, item)
    row = ExpertMarketEntitlement(
        tenant_id=ctx.tenant_id,
        item_id=item.id,
        user_id=user_id,
        kind=kind,
        source=source.strip()[:64],
        expires_at=expires_at,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "bundle": item.bundle, "kind": row.kind, "user_id": row.user_id}


def revoke_entitlement(db: Session, ctx: PermissionContext, entitlement_id: int) -> dict[str, Any]:
    row = db.get(ExpertMarketEntitlement, entitlement_id)
    if row is None:
        _fail("EXPERT_ENTITLEMENT_NOT_FOUND", "授权记录不存在", 404)
    item = db.get(ExpertMarketItem, row.item_id)
    if item is not None:
        _ensure_item_admin(ctx, item)
    db.delete(row)
    db.commit()
    return {"deleted": True}