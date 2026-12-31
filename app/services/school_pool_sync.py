"""从企业端公共池同步目录和能力包到学校本地市场（配置驱动）。"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import tarfile
import threading
import zipfile
from datetime import datetime, timezone
from time import monotonic
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.connector_market import ConnectorMarketItem, ConnectorMarketVersion
from app.models.expert_market import ExpertMarketItem, ExpertMarketVersion
from app.models.skill_market import SkillMarketItem, SkillMarketVersion
from app.services import connector_market_service, enterprise_pool_client, expert_package, skill_market_service
from app.services.storage import get_storage

log = logging.getLogger(__name__)

POOL_ID_RE = re.compile(r"^pool-[a-f0-9]{32}$")
_last_sync = 0.0
_sync_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _version_key(value: str) -> tuple[int, int, int]:
    numbers: list[int] = []
    for part in (value or "").split(".")[:3]:
        try:
            numbers.append(int(part))
        except ValueError:
            numbers.append(0)
    while len(numbers) < 3:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2]


def _source_fields(item: dict[str, Any]) -> dict[str, str]:
    return {
        "origin_kind": "pool",
        "source_school_code": str(item.get("sourceSchoolCode") or "")[:64],
        "source_school_name": str(item.get("sourceSchoolName") or "")[:128],
        "origin_slug": str(item.get("originSlug") or "")[:64],
    }


def _normalize_expert(data: bytes, pool_id: str, version: str, item: dict[str, Any]):
    package = expert_package.parse_expert_package(data)
    plugin = dict(package.plugin)
    plugin["bundle"] = pool_id
    plugin["version"] = version
    if str(item.get("name") or "").strip():
        plugin["displayName"] = str(item["name"]).strip()[:60]
    if str(item.get("description") or "").strip():
        plugin["displayDescription"] = str(item["description"]).strip()[:5000]
    if not str(plugin.get("resourceId") or "").strip():
        plugin["resourceId"] = "ex_" + pool_id[5:21]
    files = dict(package.files)
    files["plugin.json"] = json.dumps(plugin, ensure_ascii=False).encode()
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode="w:gz") as archive:
        for name in sorted(files):
            value = files[name]
            info = tarfile.TarInfo(name)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    normalized = target.getvalue()
    return normalized, expert_package.parse_expert_package(normalized)


def _normalize_connector(data: bytes, pool_id: str, version: str, item: dict[str, Any]):
    files = connector_market_service._read_zip(data)
    plugin = json.loads(files["plugin.json"].decode("utf-8"))
    if not isinstance(plugin, dict):
        raise ValueError("plugin.json 必须是对象")
    plugin["name"] = pool_id
    plugin["version"] = version
    if str(item.get("name") or "").strip():
        extensions = plugin.get("extensions")
        if not isinstance(extensions, dict):
            extensions = {}
            plugin["extensions"] = extensions
        ai = extensions.get("ai.enjiu")
        if not isinstance(ai, dict):
            ai = {}
            extensions["ai.enjiu"] = ai
        ai["displayName"] = str(item["name"]).strip()[:120]
    files["plugin.json"] = json.dumps(plugin, ensure_ascii=False).encode()
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            archive.writestr(name, files[name])
    normalized = target.getvalue()
    return normalized, connector_market_service._parse_package(
        normalized, slug_override=pool_id, version_override=version
    )


def _save_expert(db: Session, pool_id: str, version: str, item: dict[str, Any], version_item: dict[str, Any], raw: bytes):
    normalized, parsed = _normalize_expert(raw, pool_id, version, item)
    source = _source_fields(item)
    row = db.scalar(select(ExpertMarketItem).where(
        ExpertMarketItem.tenant_id.is_(None),
        ExpertMarketItem.bundle == pool_id,
    ))
    if row is None:
        row = ExpertMarketItem(
            tenant_id=None,
            bundle=pool_id,
            status="published",
            visibility="tenant",
            access_policy_json=json.dumps({"kind": "free"}),
            created_by=None,
        )
        db.add(row)
    row.display_name = parsed.display_name[:60]
    row.profession = parsed.profession[:40]
    row.description = str(item.get("description") or parsed.description)[:5000]
    row.category = (str(item.get("category") or parsed.category))[:40]
    row.tags_json = json.dumps(parsed.tags, ensure_ascii=False)
    row.resource_id = parsed.resource_id or ("ex_" + pool_id[5:21])
    row.status = "published"
    row.publisher_name = source["source_school_name"][:80]
    for key, value in source.items():
        setattr(row, key, value)
    db.flush()
    existing = db.scalar(select(ExpertMarketVersion).where(
        ExpertMarketVersion.item_id == row.id,
        ExpertMarketVersion.semver == version,
    ))
    if existing is None:
        key = f"expert_market/platform/{pool_id}/{version}.tar.gz"
        stored = get_storage().save_bytes(key, normalized, content_type="application/gzip")
        version_row = ExpertMarketVersion(
            item_id=row.id,
            semver=version,
            storage_key=stored.key,
            sha256=parsed.sha256,
            fingerprint=parsed.fingerprint,
            size=parsed.size,
            file_count=parsed.file_count,
            prompt_chars=parsed.prompt_chars,
            plugin_json=json.dumps(parsed.plugin, ensure_ascii=False),
            agent_md=parsed.agent_md,
            status="published",
            changelog="",
            published_by=None,
            published_at=_now(),
        )
        db.add(version_row)
        db.flush()
    else:
        version_row = existing
    latest = str(item.get("latestVersion") or "")
    if latest:
        latest_row = db.scalar(select(ExpertMarketVersion).where(
            ExpertMarketVersion.item_id == row.id,
            ExpertMarketVersion.semver == latest,
            ExpertMarketVersion.status == "published",
        ))
        if latest_row is not None:
            row.latest_version_id = latest_row.id
    elif row.latest_version_id is None:
        row.latest_version_id = version_row.id
    row.updated_at = _now()


def _save_skill(db: Session, pool_id: str, version: str, item: dict[str, Any], version_item: dict[str, Any], raw: bytes):
    parsed = skill_market_service._parse_package(raw, slug_override=pool_id, version_override=version)
    source = _source_fields(item)
    row = db.scalar(select(SkillMarketItem).where(
        SkillMarketItem.tenant_id.is_(None),
        SkillMarketItem.slug == pool_id,
    ))
    if row is None:
        row = SkillMarketItem(
            tenant_id=None,
            slug=pool_id,
            status="published",
            visibility="tenant",
            created_by=None,
        )
        db.add(row)
    row.name = (str(item.get("name") or "").strip() or parsed.name)[:120]
    row.description = str(item.get("description") or parsed.description)[:5000]
    row.category = (str(item.get("category") or "").strip() or parsed.category)[:40]
    tags = item.get("tags") if isinstance(item.get("tags"), list) else parsed.tags
    row.tags_json = json.dumps([str(tag) for tag in tags][:10], ensure_ascii=False)
    row.status = "published"
    row.publisher_name = source["source_school_name"][:80]
    for key, value in source.items():
        setattr(row, key, value)
    db.flush()
    existing = db.scalar(select(SkillMarketVersion).where(
        SkillMarketVersion.item_id == row.id,
        SkillMarketVersion.semver == version,
    ))
    if existing is None:
        key = f"skill-market/tenants/public/{pool_id}/{version}.zip"
        stored = get_storage().save_bytes(key, raw, content_type="application/zip")
        db.add(SkillMarketVersion(
            item_id=row.id,
            semver=version,
            sha256=parsed.sha256,
            fingerprint=parsed.fingerprint,
            size=parsed.size,
            file_count=parsed.file_count,
            prompt_chars=parsed.prompt_chars,
            allowed_tools_json=json.dumps(parsed.allowed_tools, ensure_ascii=False),
            changelog="",
            status="published",
            published_at=_now(),
        ))
    latest = str(item.get("latestVersion") or "")
    if latest and (not row.latest_version or _version_key(latest) >= _version_key(row.latest_version)):
        row.latest_version = latest
    elif not row.latest_version:
        row.latest_version = version
    row.updated_at = _now()


def _save_connector(db: Session, pool_id: str, version: str, item: dict[str, Any], version_item: dict[str, Any], raw: bytes):
    normalized, parsed = _normalize_connector(raw, pool_id, version, item)
    source = _source_fields(item)
    row = db.scalar(select(ConnectorMarketItem).where(
        ConnectorMarketItem.tenant_id.is_(None),
        ConnectorMarketItem.slug == pool_id,
    ))
    if row is None:
        row = ConnectorMarketItem(
            tenant_id=None,
            slug=pool_id,
            status="published",
            visibility="tenant",
            created_by=None,
        )
        db.add(row)
    row.name = (str(item.get("name") or "").strip() or parsed.name)[:120]
    row.display_name = (str(item.get("name") or "").strip() or parsed.display_name)[:120]
    row.description = str(item.get("description") or parsed.description)[:5000]
    row.category = (str(item.get("category") or "").strip() or parsed.category)[:40]
    tags = item.get("tags") if isinstance(item.get("tags"), list) else parsed.tags
    row.tags_json = json.dumps([str(tag) for tag in tags][:10], ensure_ascii=False)
    row.status = "published"
    row.publisher_name = source["source_school_name"][:80]
    for key, value in source.items():
        setattr(row, key, value)
    db.flush()
    existing = db.scalar(select(ConnectorMarketVersion).where(
        ConnectorMarketVersion.item_id == row.id,
        ConnectorMarketVersion.semver == version,
    ))
    if existing is None:
        key = f"connector-market/public/{pool_id}/{version}.zip"
        stored = get_storage().save_bytes(key, normalized, content_type="application/zip")
        db.add(ConnectorMarketVersion(
            item_id=row.id,
            semver=version,
            sha256=parsed.sha256,
            fingerprint=parsed.fingerprint,
            size=parsed.size,
            file_count=parsed.file_count,
            mcp_url=parsed.mcp_url,
            auth_json=json.dumps(parsed.auth, ensure_ascii=False),
            changelog="",
            status="published",
            published_at=_now(),
        ))
    latest = str(item.get("latestVersion") or "")
    if latest and (not row.latest_version or _version_key(latest) >= _version_key(row.latest_version)):
        row.latest_version = latest
    elif not row.latest_version:
        row.latest_version = version
    row.updated_at = _now()


def sync_pool_item(db: Session, item: dict[str, Any]) -> None:
    kind = str(item.get("kind") or "")
    pool_id = str(item.get("id") or "")
    if kind not in ("expert", "skill", "connector") or not POOL_ID_RE.fullmatch(pool_id):
        return
    detail = enterprise_pool_client.get_pool_item(pool_id)
    versions = detail.get("versions")
    if not isinstance(versions, list):
        return
    ordered = [entry for entry in versions if isinstance(entry, dict) and entry.get("version")]
    ordered.sort(key=lambda entry: _version_key(str(entry.get("version"))))
    for version_item in ordered:
        version = str(version_item.get("version") or "")
        expected = str(version_item.get("sha256") or "").lower()
        if not version or not expected:
            continue
        if kind == "expert":
            existing_item = db.scalar(select(ExpertMarketItem).where(
                ExpertMarketItem.tenant_id.is_(None), ExpertMarketItem.bundle == pool_id
            ))
        elif kind == "skill":
            existing_item = db.scalar(select(SkillMarketItem).where(
                SkillMarketItem.tenant_id.is_(None), SkillMarketItem.slug == pool_id
            ))
        else:
            existing_item = db.scalar(select(ConnectorMarketItem).where(
                ConnectorMarketItem.tenant_id.is_(None), ConnectorMarketItem.slug == pool_id
            ))
        version_model = {
            "expert": ExpertMarketVersion,
            "skill": SkillMarketVersion,
            "connector": ConnectorMarketVersion,
        }[kind]
        if existing_item is not None:
            existing_version = db.scalar(select(version_model).where(
                version_model.item_id == existing_item.id,
                version_model.semver == version,
            ))
            if existing_version is not None:
                continue
        raw = enterprise_pool_client.download_pool_package(pool_id, version)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError(f"公共池能力包校验失败：{pool_id} v{version}")
        if kind == "expert":
            _save_expert(db, pool_id, version, detail, version_item, raw)
        elif kind == "skill":
            _save_skill(db, pool_id, version, detail, version_item, raw)
        else:
            _save_connector(db, pool_id, version, detail, version_item, raw)
    db.commit()


def ensure_synced(db: Session) -> None:
    global _last_sync
    if not enterprise_pool_client.configured():
        return
    now = monotonic()
    ttl = max(1, int(settings.ENTERPRISE_POOL_SYNC_TTL_SECONDS or 60))
    if now - _last_sync < ttl:
        return
    if not _sync_lock.acquire(blocking=False):
        return
    try:
        if monotonic() - _last_sync < ttl:
            return
        for kind in ("expert", "skill", "connector"):
            try:
                items = enterprise_pool_client.list_pool_items(kind)
            except Exception as exc:  # noqa: BLE001
                log.warning("读取企业端公共池目录失败 kind=%s：%s", kind, exc)
                continue
            for item in items:
                pool_id = str(item.get("id") or "")
                if not POOL_ID_RE.fullmatch(pool_id):
                    continue
                try:
                    sync_pool_item(db, item)
                except Exception as exc:  # noqa: BLE001
                    db.rollback()
                    log.warning("同步公共池能力失败 id=%s：%s", pool_id, exc)
        _last_sync = monotonic()
    finally:
        _sync_lock.release()
