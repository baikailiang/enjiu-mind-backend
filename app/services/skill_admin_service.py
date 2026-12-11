"""学校技能管理：列表 / 导入新版本 / 版本切换 / 启停 / 角色开放。

技能包本体复用 `skill_pack_service`（zip 解析、体检、存储、清单）；
本模块只维护版本记录与角色开放，并保证「重复版本不覆盖」。
"""
import logging
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.school_skill import SchoolSkillRoleGrant, SchoolSkillVersion
from app.models.skill_pack import (
    SKILL_STATUS_DISABLED,
    SKILL_STATUS_ENABLED,
    SkillPack,
)
from app.services import model_role_directory
from app.services import skill_pack_service as svc

log = logging.getLogger(__name__)


class SkillAdminError(ValueError):
    """导入校验失败 / 版本重复 / 状态不允许等。"""


class SkillAdminNotFound(LookupError):
    """技能包或版本不存在。"""


class SkillRoleNotInDirectoryError(ValueError):
    """角色目录里没有这个角色。"""


def get_pack(db: Session, tenant_id: int, pack_id: int) -> Optional[SkillPack]:
    return db.scalar(
        select(SkillPack).where(
            SkillPack.id == int(pack_id), SkillPack.tenant_id == int(tenant_id)
        )
    )


def get_pack_or_404(db: Session, tenant_id: int, pack_id: int) -> SkillPack:
    pack = get_pack(db, tenant_id, pack_id)
    if pack is None:
        raise SkillAdminNotFound("技能不存在")
    return pack


def active_version(db: Session, pack: SkillPack) -> Optional[SchoolSkillVersion]:
    return db.scalar(
        select(SchoolSkillVersion).where(
            SchoolSkillVersion.tenant_id == int(pack.tenant_id),
            SchoolSkillVersion.skill_pack_id == int(pack.id),
            SchoolSkillVersion.is_active.is_(True),
        )
    )


def _current_version(db: Session, pack: SkillPack) -> str:
    row = active_version(db, pack)
    return str(row.version) if row is not None else str(pack.version or "1")


def list_skills(
    db: Session,
    tenant_id: int,
    *,
    q: Optional[str] = None,
    status: Optional[str] = None,
) -> list[dict[str, Any]]:
    stmt = select(SkillPack).where(SkillPack.tenant_id == int(tenant_id))
    keyword = str(q or "").strip()
    if keyword:
        stmt = stmt.where(
            SkillPack.name.ilike(f"%{keyword}%")
            | SkillPack.display_name.ilike(f"%{keyword}%")
        )
    if status in (SKILL_STATUS_ENABLED, SKILL_STATUS_DISABLED):
        stmt = stmt.where(SkillPack.status == status)
    packs = db.scalars(stmt.order_by(SkillPack.id.desc())).all()
    roles_map = granted_role_names_map(db, tenant_id, [int(p.id) for p in packs])
    return [
        {
            "id": int(pack.id),
            "name": str(pack.display_name or pack.name),
            "version": _current_version(db, pack),
            "import_label": "导入成功",
            "status": str(pack.status),
            "enabled": str(pack.status) == SKILL_STATUS_ENABLED,
            "roles": roles_map.get(int(pack.id), []),
        }
        for pack in packs
    ]


def detail(db: Session, tenant_id: int, pack_id: int) -> dict[str, Any]:
    pack = get_pack_or_404(db, tenant_id, pack_id)
    roles = granted_role_names_map(db, tenant_id, [int(pack.id)]).get(int(pack.id), [])
    return {
        "id": int(pack.id),
        "name": str(pack.display_name or pack.name),
        "version": _current_version(db, pack),
        "import_label": "导入成功",
        "status": str(pack.status),
        "enabled": str(pack.status) == SKILL_STATUS_ENABLED,
        "file_count": int(pack.file_count or 0),
        "roles": roles,
    }


def _next_version(db: Session, tenant_id: int, pack: Optional[SkillPack], manifest_version: str) -> str:
    explicit = str(manifest_version or "").strip()
    if explicit:
        return explicit
    rows = (
        db.scalars(
            select(SchoolSkillVersion).where(
                SchoolSkillVersion.tenant_id == int(tenant_id),
                SchoolSkillVersion.skill_pack_id == int(pack.id),
            )
        ).all()
        if pack is not None
        else []
    )
    best = 0
    for row in rows:
        try:
            best = max(best, int(str(row.version).lstrip("vV")))
        except ValueError:
            continue
    if best == 0 and pack is not None:
        try:
            best = int(str(pack.version or "0").lstrip("vV"))
        except ValueError:
            best = 0
    return str(best + 1)


def import_skill(
    db: Session,
    ctx,
    *,
    filename: str,
    data: bytes,
) -> SkillPack:
    """导入 zip：解析体检 → 重复版本拒绝 → 落库 → 记录新版本并设为当前。"""
    if not data:
        raise SkillAdminError("上传的文件为空")
    try:
        files = svc.unpack_zip_bytes(data)
        analysis = svc.analyze_pack(files)
    except svc.SkillPackError as exc:
        raise SkillAdminError(str(exc)) from exc
    if analysis.errors:
        raise SkillAdminError(
            "技能包不符合 Agent Skills 规范：" + "；".join(analysis.errors)
        )

    name = analysis.manifest.name
    existing = db.scalar(
        select(SkillPack).where(
            SkillPack.tenant_id == int(ctx.tenant_id), SkillPack.name == name
        )
    )
    version = _next_version(
        db,
        ctx.tenant_id,
        existing,
        analysis.manifest.metadata.get("version", ""),
    )
    if existing is not None and db.scalar(
        select(SchoolSkillVersion).where(
            SchoolSkillVersion.tenant_id == int(ctx.tenant_id),
            SchoolSkillVersion.skill_pack_id == int(existing.id),
            SchoolSkillVersion.version == version,
        )
    ) is not None:
        raise SkillAdminError(f"版本 {version} 已存在，重复版本不会覆盖")

    try:
        pack, _analysis = svc.create_or_replace_pack(
            db,
            tenant_id=ctx.tenant_id,
            owner_id=ctx.user_id,
            files=files,
            source_type="zip",
            source_url=filename,
            replace=True,
        )
    except svc.SkillPackError as exc:
        raise SkillAdminError(str(exc)) from exc

    pack.version = version
    pack.status = SKILL_STATUS_ENABLED
    for row in db.scalars(
        select(SchoolSkillVersion).where(
            SchoolSkillVersion.tenant_id == int(ctx.tenant_id),
            SchoolSkillVersion.skill_pack_id == int(pack.id),
        )
    ).all():
        row.is_active = False
    db.add(
        SchoolSkillVersion(
            tenant_id=int(ctx.tenant_id),
            skill_pack_id=int(pack.id),
            version=version,
            imported_at=datetime.now(),
            file_count=len(analysis.files),
            is_active=True,
        )
    )
    db.commit()
    db.refresh(pack)
    log.info(
        "skill import: tenant=%s pack=%s version=%s files=%s",
        ctx.tenant_id, pack.id, version, len(analysis.files),
    )
    return pack


def list_versions(
    db: Session, tenant_id: int, pack_id: int, *, q: Optional[str] = None
) -> list[dict[str, Any]]:
    pack = get_pack_or_404(db, tenant_id, pack_id)
    stmt = select(SchoolSkillVersion).where(
        SchoolSkillVersion.tenant_id == int(tenant_id),
        SchoolSkillVersion.skill_pack_id == int(pack.id),
    )
    keyword = str(q or "").strip()
    if keyword:
        stmt = stmt.where(SchoolSkillVersion.version.ilike(f"%{keyword}%"))
    rows = db.scalars(stmt.order_by(SchoolSkillVersion.imported_at.desc())).all()
    return [
        {
            "id": int(row.id),
            "version": str(row.version),
            "imported_at": row.imported_at.isoformat() if row.imported_at else None,
            "file_count": int(row.file_count or 0),
            "is_active": bool(row.is_active),
        }
        for row in rows
    ]


def activate_version(
    db: Session, tenant_id: int, pack_id: int, version_id: int
) -> dict[str, Any]:
    pack = get_pack_or_404(db, tenant_id, pack_id)
    target = db.scalar(
        select(SchoolSkillVersion).where(
            SchoolSkillVersion.id == int(version_id),
            SchoolSkillVersion.tenant_id == int(tenant_id),
            SchoolSkillVersion.skill_pack_id == int(pack.id),
        )
    )
    if target is None:
        raise SkillAdminNotFound("版本不存在")
    for row in db.scalars(
        select(SchoolSkillVersion).where(
            SchoolSkillVersion.tenant_id == int(tenant_id),
            SchoolSkillVersion.skill_pack_id == int(pack.id),
        )
    ).all():
        row.is_active = int(row.id) == int(target.id)
    pack.version = str(target.version)
    db.commit()
    db.refresh(pack)
    return detail(db, tenant_id, pack_id)


def set_enabled(
    db: Session, tenant_id: int, pack_id: int, enabled: bool
) -> dict[str, Any]:
    pack = get_pack_or_404(db, tenant_id, pack_id)
    pack.status = SKILL_STATUS_ENABLED if enabled else SKILL_STATUS_DISABLED
    db.commit()
    return detail(db, tenant_id, pack_id)


# ── 角色开放 ─────────────────────────────────────────────────────────────────

def _dedupe_roles(tenant_id: int) -> list[model_role_directory.DirectoryRole]:
    seen: set[str] = set()
    roles: list[model_role_directory.DirectoryRole] = []
    for role in model_role_directory.list_roles(tenant_id):
        ref = str(role.ref or "").strip()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        roles.append(
            model_role_directory.DirectoryRole(ref=ref, name=str(role.name or ""))
        )
    return roles


def list_role_grants(
    db: Session, tenant_id: int, pack_id: int
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(SchoolSkillRoleGrant).where(
            SchoolSkillRoleGrant.tenant_id == int(tenant_id),
            SchoolSkillRoleGrant.skill_pack_id == int(pack_id),
        )
    ).all()
    by_ref = {str(row.role_ref): row for row in rows}
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for role in _dedupe_roles(tenant_id):
        seen.add(role.ref)
        row = by_ref.get(role.ref)
        items.append(
            {
                "ref": role.ref,
                "name": role.name or (row.role_name if row is not None else ""),
                "granted": bool(row.granted) if row is not None else False,
                "missing": False,
            }
        )
    for ref, row in by_ref.items():
        if ref in seen:
            continue
        items.append(
            {
                "ref": ref,
                "name": str(row.role_name or ""),
                "granted": bool(row.granted),
                "missing": True,
            }
        )
    return items


def granted_role_names_map(
    db: Session, tenant_id: int, pack_ids: list[int]
) -> dict[int, list[str]]:
    if not pack_ids:
        return {}
    rows = db.scalars(
        select(SchoolSkillRoleGrant).where(
            SchoolSkillRoleGrant.tenant_id == int(tenant_id),
            SchoolSkillRoleGrant.skill_pack_id.in_(pack_ids),
            SchoolSkillRoleGrant.granted.is_(True),
        )
    ).all()
    result: dict[int, list[str]] = {}
    for row in rows:
        result.setdefault(int(row.skill_pack_id), []).append(str(row.role_name))
    return result


def grant_role(
    db: Session,
    tenant_id: int,
    pack_id: int,
    role_ref: str,
    *,
    actor_id: Optional[int] = None,
) -> dict[str, Any]:
    ref = str(role_ref or "").strip()
    role = model_role_directory.find_role(tenant_id, ref)
    if role is None:
        raise SkillRoleNotInDirectoryError("角色不在当前角色目录中")
    row = db.scalar(
        select(SchoolSkillRoleGrant).where(
            SchoolSkillRoleGrant.tenant_id == int(tenant_id),
            SchoolSkillRoleGrant.skill_pack_id == int(pack_id),
            SchoolSkillRoleGrant.role_ref == ref,
        )
    )
    if row is not None:
        row.role_name = role.name
        row.granted = True
        db.commit()
    else:
        row = SchoolSkillRoleGrant(
            tenant_id=int(tenant_id),
            skill_pack_id=int(pack_id),
            role_ref=ref,
            role_name=role.name,
            granted=True,
            granted_by=actor_id,
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = db.scalar(
                select(SchoolSkillRoleGrant).where(
                    SchoolSkillRoleGrant.tenant_id == int(tenant_id),
                    SchoolSkillRoleGrant.skill_pack_id == int(pack_id),
                    SchoolSkillRoleGrant.role_ref == ref,
                )
            )
            if row is None:
                raise
            row.role_name = role.name
            row.granted = True
            db.commit()
    return {"ref": ref, "name": role.name, "granted": True, "missing": False}


def revoke_role(db: Session, tenant_id: int, pack_id: int, role_ref: str) -> None:
    ref = str(role_ref or "").strip()
    row = db.scalar(
        select(SchoolSkillRoleGrant).where(
            SchoolSkillRoleGrant.tenant_id == int(tenant_id),
            SchoolSkillRoleGrant.skill_pack_id == int(pack_id),
            SchoolSkillRoleGrant.role_ref == ref,
        )
    )
    if row is None:
        return
    row.granted = False
    db.commit()
