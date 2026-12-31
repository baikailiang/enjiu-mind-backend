"""学校管理端组织资料库服务：组织树、资料上传与跨组织迁移。"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.school_library import SchoolLibraryMaterial
from app.models.tenant import DEFAULT_TENANT_ID, OrgUnit, UserOrgUnit
from app.models.user import User
from app.services.storage import StorageError, get_storage

log = logging.getLogger(__name__)

MAX_MATERIAL_BYTES = 32 * 1024 * 1024
MAX_MATERIAL_NAME = 255
MAX_SELECTED_MATERIALS = 200


def _material_out(row: SchoolLibraryMaterial) -> dict:
    return {
        "id": int(row.id),
        "org_unit_id": int(row.org_unit_id),
        "name": str(row.name),
        "version": int(row.version or 1),
        "size_bytes": int(row.size_bytes or 0),
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
    }


def _path_map(units: list[OrgUnit]) -> dict[int, str]:
    by_id = {int(unit.id): unit for unit in units}
    paths: dict[int, str] = {}

    def path_of(unit_id: int) -> str:
        if unit_id in paths:
            return paths[unit_id]
        parts: list[str] = []
        seen: set[int] = set()
        current = by_id.get(unit_id)
        while current is not None and int(current.id) not in seen:
            seen.add(int(current.id))
            parts.append(str(current.name))
            current = by_id.get(int(current.parent_id)) if current.parent_id is not None else None
        value = " / ".join(reversed(parts))
        paths[unit_id] = value
        return value

    for unit_id in by_id:
        path_of(unit_id)
    return paths


def _tenant_units(db: Session, tenant_id: int) -> list[OrgUnit]:
    return list(
        db.scalars(
            select(OrgUnit).where(OrgUnit.tenant_id == tenant_id).order_by(OrgUnit.id.asc())
        ).all()
    )


def _org_out(
    unit: OrgUnit, path: str, material_count: int
) -> dict:
    archived = unit.archived_at is not None
    return {
        "id": int(unit.id),
        "name": str(unit.name),
        "unit_type": str(unit.unit_type),
        "parent_id": int(unit.parent_id) if unit.parent_id is not None else None,
        "path": path,
        "archived": archived,
        "archived_at": unit.archived_at.isoformat() if unit.archived_at else None,
        "material_count": material_count,
    }


def _get_unit(db: Session, tenant_id: int, org_id: int) -> OrgUnit:
    unit = db.get(OrgUnit, org_id)
    if unit is None or int(unit.tenant_id) != int(tenant_id):
        raise HTTPException(404, "组织不存在")
    return unit


def _material_counts(db: Session, tenant_id: int) -> dict[int, int]:
    return {
        int(org_id): int(count)
        for org_id, count in db.execute(
            select(SchoolLibraryMaterial.org_unit_id, func.count())
            .where(SchoolLibraryMaterial.tenant_id == tenant_id)
            .group_by(SchoolLibraryMaterial.org_unit_id)
        ).all()
    }


def _org_payload(db: Session, unit: OrgUnit) -> dict:
    units = _tenant_units(db, int(unit.tenant_id))
    paths = _path_map(units)
    counts = _material_counts(db, int(unit.tenant_id))
    return _org_out(unit, paths.get(int(unit.id), str(unit.name)), counts.get(int(unit.id), 0))


def list_org_libraries(db: Session, tenant_id: int) -> dict:
    units = _tenant_units(db, tenant_id)
    paths = _path_map(units)
    counts = _material_counts(db, tenant_id)
    active: list[dict] = []
    deleted: list[dict] = []
    for unit in units:
        item = _org_out(unit, paths.get(int(unit.id), str(unit.name)), counts.get(int(unit.id), 0))
        if unit.archived_at is None:
            active.append(item)
        elif item["material_count"] > 0:
            deleted.append(item)
    return {"active": active, "deleted": deleted}


def get_org_materials(db: Session, tenant_id: int, org_id: int) -> dict:
    unit = _get_unit(db, tenant_id, org_id)
    rows = list(
        db.scalars(
            select(SchoolLibraryMaterial)
            .where(
                SchoolLibraryMaterial.tenant_id == tenant_id,
                SchoolLibraryMaterial.org_unit_id == org_id,
            )
            .order_by(SchoolLibraryMaterial.updated_at.desc(), SchoolLibraryMaterial.id.desc())
        ).all()
    )
    paths = _path_map(_tenant_units(db, tenant_id))
    org = _org_out(unit, paths.get(int(unit.id), str(unit.name)), len(rows))
    return {"org": org, "materials": [_material_out(row) for row in rows]}


def _material_name(filename: str) -> str:
    raw = str(filename or "").replace("\\", "/")
    name = raw.rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."}:
        raise HTTPException(400, "资料名称无效")
    if len(name) > MAX_MATERIAL_NAME:
        raise HTTPException(400, "资料名称过长")
    if any(ch in name for ch in "\x00\r\n"):
        raise HTTPException(400, "资料名称无效")
    return name


def _storage_key(tenant_id: int, org_id: int, name: str) -> str:
    base = Path(name.replace("\\", "/")).name
    safe = "".join(
        ch if (ch.isascii() and (ch.isalnum() or ch in "._-()")) else "_" for ch in base
    )[:80] or "file"
    return f"tenants/{int(tenant_id)}/school_library/orgs/{int(org_id)}/{uuid4().hex}_{safe}"


def _delete_object_quietly(storage, key: str) -> None:
    if not key:
        return
    try:
        storage.delete(key)
    except Exception:  # noqa: BLE001 - 旧文件清理失败不影响主流程
        log.warning("清理旧资料文件失败：%s", key, exc_info=True)


def upload_material(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    org_id: int,
    filename: str,
    content_type: str,
    data: bytes,
) -> SchoolLibraryMaterial:
    unit = _get_unit(db, tenant_id, org_id)
    if unit.archived_at is not None:
        raise HTTPException(409, "组织已删除，不能上传资料")
    if not data:
        raise HTTPException(400, "上传文件为空")
    if len(data) > MAX_MATERIAL_BYTES:
        raise HTTPException(413, "文件不能超过 32 MiB")
    name = _material_name(filename)
    checksum = hashlib.sha256(data).hexdigest()
    key = _storage_key(tenant_id, org_id, name)
    storage = get_storage()
    try:
        stored = storage.save_bytes(key, data, (content_type or "")[:128])
    except (StorageError, OSError) as exc:
        raise HTTPException(503, "资料存储暂不可用，请稍后重试") from exc
    if int(getattr(stored, "size", len(data))) != len(data):
        _delete_object_quietly(storage, key)
        raise HTTPException(503, "资料存储写入不完整，请重试")

    now = datetime.now()
    existing = db.scalar(
        select(SchoolLibraryMaterial).where(
            SchoolLibraryMaterial.tenant_id == tenant_id,
            SchoolLibraryMaterial.org_unit_id == org_id,
            SchoolLibraryMaterial.name == name,
        )
    )
    if existing is not None:
        old_key = existing.storage_key
        existing.version = int(existing.version or 0) + 1
        existing.storage_key = key
        existing.checksum = checksum
        existing.size_bytes = len(data)
        existing.content_type = (content_type or "")[:128]
        existing.uploaded_by = int(user_id)
        existing.updated_at = now
        try:
            db.commit()
        except Exception:
            db.rollback()
            _delete_object_quietly(storage, key)
            raise
        db.refresh(existing)
        if old_key and old_key != key:
            _delete_object_quietly(storage, old_key)
        return existing

    row = SchoolLibraryMaterial(
        tenant_id=tenant_id,
        org_unit_id=org_id,
        name=name,
        version=1,
        storage_key=key,
        checksum=checksum,
        size_bytes=len(data),
        content_type=(content_type or "")[:128],
        uploaded_by=int(user_id),
        updated_at=now,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        _delete_object_quietly(storage, key)
        raise HTTPException(409, "该资料正在上传，请稍后重试") from exc
    except Exception:
        db.rollback()
        _delete_object_quietly(storage, key)
        raise
    db.refresh(row)
    return row


def _migration_inputs(
    db: Session, tenant_id: int, source_org_id: int, target_org_id: int, material_ids: list[int]
) -> tuple[OrgUnit, OrgUnit, list[SchoolLibraryMaterial]]:
    source = _get_unit(db, tenant_id, source_org_id)
    target = _get_unit(db, tenant_id, target_org_id)
    if int(source.id) == int(target.id):
        raise HTTPException(400, "目标资料库不能与来源资料库相同")
    if target.archived_at is not None:
        raise HTTPException(409, "目标组织已删除，不能迁入资料")
    ids = list(dict.fromkeys(int(item) for item in material_ids))
    if not ids:
        raise HTTPException(400, "请选择要迁移的资料")
    if len(ids) > MAX_SELECTED_MATERIALS:
        raise HTTPException(400, "单次最多迁移 200 份资料")
    rows = list(
        db.scalars(
            select(SchoolLibraryMaterial).where(
                SchoolLibraryMaterial.tenant_id == tenant_id,
                SchoolLibraryMaterial.org_unit_id == source_org_id,
                SchoolLibraryMaterial.id.in_(ids),
            )
        ).all()
    )
    if len(rows) != len(ids):
        raise HTTPException(404, "所选资料不存在或已被移动，请刷新后重试")
    order = {material_id: index for index, material_id in enumerate(ids)}
    rows.sort(key=lambda row: order.get(int(row.id), 0))
    return source, target, rows


def _conflicts(
    db: Session, tenant_id: int, target_org_id: int, rows: list[SchoolLibraryMaterial]
) -> list[dict]:
    if not rows:
        return []
    names = [row.name for row in rows]
    existing = list(
        db.scalars(
            select(SchoolLibraryMaterial).where(
                SchoolLibraryMaterial.tenant_id == tenant_id,
                SchoolLibraryMaterial.org_unit_id == target_org_id,
                SchoolLibraryMaterial.name.in_(names),
            )
        ).all()
    )
    by_name = {row.name: int(row.version) for row in existing}
    return [
        {"name": name, "existing_version": by_name[name]}
        for name in names
        if name in by_name
    ]


def preview_migration(
    db: Session,
    *,
    tenant_id: int,
    source_org_id: int,
    target_org_id: int,
    material_ids: list[int],
) -> dict:
    _, target, rows = _migration_inputs(
        db, tenant_id, source_org_id, target_org_id, material_ids
    )
    return {
        "conflicts": _conflicts(db, tenant_id, target_org_id, rows),
        "target": _org_payload(db, target),
    }


def migrate_materials(
    db: Session,
    *,
    tenant_id: int,
    source_org_id: int,
    target_org_id: int,
    material_ids: list[int],
) -> dict:
    source, target, rows = _migration_inputs(
        db, tenant_id, source_org_id, target_org_id, material_ids
    )
    conflicts = _conflicts(db, tenant_id, target_org_id, rows)
    if conflicts:
        names = "、".join(f"「{item['name']}」" for item in conflicts)
        raise HTTPException(
            409,
            f"目标已存在{names}。{len(rows)} 份资料仍在{source.name}资料库，"
            "请更换目标或取消选择冲突资料。",
        )
    for row in rows:
        row.org_unit_id = target_org_id
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            409, "目标资料库已存在同名资料，请更换目标或取消选择冲突资料。"
        ) from exc
    for row in rows:
        db.refresh(row)
    return {
        "moved": [_material_out(row) for row in rows],
        "source": _org_payload(db, source),
        "target": _org_payload(db, target),
    }

def _user_tenant(user: User) -> int:
    return int(user.tenant_id or DEFAULT_TENANT_ID)


def _user_org_unit(db: Session, user: User, org_id: int) -> OrgUnit:
    unit = db.scalar(
        select(OrgUnit)
        .join(UserOrgUnit, UserOrgUnit.org_unit_id == OrgUnit.id)
        .where(
            OrgUnit.id == org_id,
            OrgUnit.tenant_id == _user_tenant(user),
            OrgUnit.archived_at.is_(None),
            UserOrgUnit.user_id == user.id,
        )
        .limit(1)
    )
    if unit is None:
        raise HTTPException(404, "组织资料库不存在或无权访问")
    return unit


def _desktop_material_out(row: SchoolLibraryMaterial) -> dict:
    return {
        "id": int(row.id),
        "org_unit_id": int(row.org_unit_id),
        "name": str(row.name),
        "version": int(row.version or 1),
        "size_bytes": int(row.size_bytes or 0),
        "content_type": str(row.content_type or ""),
        "updated_at": row.updated_at.isoformat() if row.updated_at else "",
    }


def list_user_org_libraries(db: Session, user: User) -> list[dict]:
    tenant_id = _user_tenant(user)
    units = list(
        db.scalars(
            select(OrgUnit)
            .join(UserOrgUnit, UserOrgUnit.org_unit_id == OrgUnit.id)
            .where(
                UserOrgUnit.user_id == user.id,
                OrgUnit.tenant_id == tenant_id,
                OrgUnit.archived_at.is_(None),
            )
            .order_by(OrgUnit.id.asc())
        ).all()
    )
    if not units:
        return []
    paths = _path_map(_tenant_units(db, tenant_id))
    stats = {
        int(org_id): (int(count), latest)
        for org_id, count, latest in db.execute(
            select(
                SchoolLibraryMaterial.org_unit_id,
                func.count(),
                func.max(SchoolLibraryMaterial.updated_at),
            )
            .where(SchoolLibraryMaterial.tenant_id == tenant_id)
            .group_by(SchoolLibraryMaterial.org_unit_id)
        ).all()
    }
    items: list[dict] = []
    seen: set[int] = set()
    for unit in units:
        org_id = int(unit.id)
        if org_id in seen:
            continue
        seen.add(org_id)
        count, latest = stats.get(org_id, (0, None))
        items.append({
            "id": org_id,
            "name": str(unit.name),
            "unit_type": str(unit.unit_type),
            "path": paths.get(org_id, str(unit.name)),
            "material_count": int(count),
            "updated_at": latest.isoformat() if latest else "",
        })
    return items


def get_user_org_materials(db: Session, user: User, org_id: int, query: str = "") -> dict:
    unit = _user_org_unit(db, user, org_id)
    tenant_id = _user_tenant(user)
    total = int(
        db.scalar(
            select(func.count())
            .select_from(SchoolLibraryMaterial)
            .where(
                SchoolLibraryMaterial.tenant_id == tenant_id,
                SchoolLibraryMaterial.org_unit_id == org_id,
            )
        )
        or 0
    )
    stmt = select(SchoolLibraryMaterial).where(
        SchoolLibraryMaterial.tenant_id == tenant_id,
        SchoolLibraryMaterial.org_unit_id == org_id,
    )
    keyword = str(query or "").strip()
    if keyword:
        stmt = stmt.where(SchoolLibraryMaterial.name.like(f"%{keyword}%"))
    rows = list(
        db.scalars(
            stmt.order_by(SchoolLibraryMaterial.updated_at.desc(), SchoolLibraryMaterial.id.desc())
        ).all()
    )
    paths = _path_map(_tenant_units(db, tenant_id))
    org = _org_out(unit, paths.get(int(unit.id), str(unit.name)), total)
    return {"org": org, "materials": [_desktop_material_out(row) for row in rows]}


def get_user_org_material(db: Session, user: User, org_id: int, material_id: int) -> SchoolLibraryMaterial:
    _user_org_unit(db, user, org_id)
    row = db.scalar(
        select(SchoolLibraryMaterial).where(
            SchoolLibraryMaterial.id == material_id,
            SchoolLibraryMaterial.tenant_id == _user_tenant(user),
            SchoolLibraryMaterial.org_unit_id == org_id,
        )
    )
    if row is None:
        raise HTTPException(404, "资料不存在")
    return row


def open_user_org_material(db: Session, user: User, org_id: int, material_id: int):
    row = get_user_org_material(db, user, org_id, material_id)
    try:
        handle = get_storage().open(row.storage_key)
    except FileNotFoundError as exc:
        raise HTTPException(404, "文件内容不存在") from exc
    except StorageError as exc:
        raise HTTPException(503, "资料存储暂不可用，请稍后重试") from exc
    return row, handle
