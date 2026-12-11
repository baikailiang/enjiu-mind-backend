"""学校专家：列表/详情/保存/启停 + 技能与知识库引用 + 角色开放。

引用资源是真实记录：技能来自 `skill_packs`，知识库来自 `knowledge_bases`
并按当前用户的可见范围过滤；专家只保存引用 id，展示时取最新名称与状态。
"""
import logging
from typing import Any, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.knowledge import KnowledgeBase
from app.models.tenant import OrgUnit
from app.models.school_expert import (
    EXPERT_SOURCE_LOCAL,
    SchoolExpert,
    SchoolExpertRoleGrant,
)
from app.models.skill_pack import SKILL_STATUS_ENABLED, SkillPack
from app.services import model_role_directory

log = logging.getLogger(__name__)


class ExpertValidationError(ValueError):
    """名称重复 / 指令为空 / 引用资源不可用等。"""


class ExpertNotFoundError(LookupError):
    """专家不存在或不属于本租户。"""


class ExpertRoleNotInDirectoryError(ValueError):
    """角色目录里没有这个角色。"""


def _skill_visible_conditions(tenant_id: int):
    return [or_(SkillPack.tenant_id.is_(None), SkillPack.tenant_id == int(tenant_id))]


def list_experts(
    db: Session, tenant_id: int, *, q: Optional[str] = None
) -> list[SchoolExpert]:
    stmt = select(SchoolExpert).where(SchoolExpert.tenant_id == int(tenant_id))
    keyword = str(q or "").strip()
    if keyword:
        stmt = stmt.where(SchoolExpert.name.ilike(f"%{keyword}%"))
    return db.scalars(stmt.order_by(SchoolExpert.id.asc())).all()


def get_expert(
    db: Session, tenant_id: int, expert_id: int
) -> Optional[SchoolExpert]:
    return db.scalar(
        select(SchoolExpert).where(
            SchoolExpert.id == int(expert_id),
            SchoolExpert.tenant_id == int(tenant_id),
        )
    )


def _name_taken(
    db: Session, tenant_id: int, name: str, *, exclude_id: Optional[int] = None
) -> bool:
    stmt = select(SchoolExpert).where(
        SchoolExpert.tenant_id == int(tenant_id), SchoolExpert.name == name
    )
    if exclude_id is not None:
        stmt = stmt.where(SchoolExpert.id != int(exclude_id))
    return db.scalar(stmt) is not None


def create_expert(
    db: Session, tenant_id: int, *, name: str, created_by: Optional[int] = None
) -> SchoolExpert:
    clean = str(name or "").strip()
    if not clean:
        raise ExpertValidationError("请输入专家名称")
    if _name_taken(db, tenant_id, clean):
        raise ExpertValidationError(f"专家名称「{clean}」已存在")
    record = SchoolExpert(
        tenant_id=int(tenant_id),
        name=clean,
        source=EXPERT_SOURCE_LOCAL,
        description="",
        instructions="",
        enabled=True,
        created_by=created_by,
    )
    db.add(record)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ExpertValidationError(f"专家名称「{clean}」已存在") from exc
    db.refresh(record)
    return record


def _validate_skill(db: Session, tenant_id: int, skill_pack_id: int) -> None:
    row = db.scalar(
        select(SkillPack).where(
            SkillPack.id == int(skill_pack_id),
            *_skill_visible_conditions(tenant_id),
        )
    )
    if row is None:
        raise ExpertValidationError("引用的技能不存在或不属于本校")


def _validate_kb(db: Session, ctx, knowledge_base_id: int) -> None:
    row = db.scalar(
        select(KnowledgeBase).where(
            KnowledgeBase.id == int(knowledge_base_id),
            KnowledgeBase.is_deleted.is_(False),
            and_(*ctx.kb_read_conditions(KnowledgeBase)),
        )
    )
    if row is None:
        raise ExpertValidationError("引用的知识库不存在或当前不可访问")


def update_expert(
    db: Session,
    ctx,
    record: SchoolExpert,
    *,
    name: Optional[str],
    description: Optional[str],
    instructions: Optional[str],
    skill_pack_id: Optional[int],
    knowledge_base_id: Optional[int],
    refs_provided: bool,
) -> SchoolExpert:
    if name is not None:
        clean = name.strip()
        if not clean:
            raise ExpertValidationError("请输入专家名称")
        if _name_taken(db, record.tenant_id, clean, exclude_id=record.id):
            raise ExpertValidationError(f"专家名称「{clean}」已存在")
        record.name = clean
    if description is not None:
        record.description = description.strip()
    if instructions is not None:
        record.instructions = instructions.strip()
        if not record.instructions:
            raise ExpertValidationError(
                "指令不能为空，请写明专家角色、输出要求与边界"
            )
    if refs_provided:
        if skill_pack_id:
            _validate_skill(db, record.tenant_id, skill_pack_id)
        if knowledge_base_id:
            _validate_kb(db, ctx, knowledge_base_id)
        record.skill_pack_id = skill_pack_id or None
        record.knowledge_base_id = knowledge_base_id or None
    db.commit()
    db.refresh(record)
    return record


def set_enabled(db: Session, record: SchoolExpert, enabled: bool) -> SchoolExpert:
    record.enabled = bool(enabled)
    db.commit()
    db.refresh(record)
    return record


def _skill_info(db: Session, record: SchoolExpert) -> Optional[dict[str, Any]]:
    if not record.skill_pack_id:
        return None
    row = db.get(SkillPack, int(record.skill_pack_id))
    if row is None:
        return {"id": int(record.skill_pack_id), "name": "", "enabled": False, "missing": True}
    return {
        "id": int(row.id),
        "name": str(row.display_name or row.name),
        "enabled": str(row.status) == SKILL_STATUS_ENABLED,
        "missing": False,
    }


_KB_VISIBILITY_LABEL = {
    "PUBLIC_TENANT": "公开可见",
    "SCOPE": "组织范围可见",
    "PRIVATE": "仅所有者",
}


def _kb_info(db: Session, record: SchoolExpert) -> Optional[dict[str, Any]]:
    if not record.knowledge_base_id:
        return None
    row = db.get(KnowledgeBase, int(record.knowledge_base_id))
    if row is None or row.is_deleted:
        return {
            "id": int(record.knowledge_base_id),
            "name": "",
            "visibility": "",
            "visibility_label": "已不可用",
            "missing": True,
        }
    visibility = str(row.visibility or "PUBLIC_TENANT")
    return {
        "id": int(row.id),
        "name": str(row.name),
        "visibility": visibility,
        "visibility_label": _KB_VISIBILITY_LABEL.get(visibility, "可见范围未知"),
        "missing": False,
    }


def serialize(db: Session, record: SchoolExpert, roles: list[str]) -> dict[str, Any]:
    skill = _skill_info(db, record)
    kb = _kb_info(db, record)
    return {
        "id": int(record.id),
        "name": str(record.name),
        "source": str(record.source),
        "description": str(record.description or ""),
        "instructions": str(record.instructions or ""),
        "enabled": bool(record.enabled),
        "reference_count": int(bool(skill)) + int(bool(kb)),
        "skill": skill,
        "knowledge_base": kb,
        "roles": roles,
    }


def granted_role_names_map(
    db: Session, tenant_id: int, expert_ids: list[int]
) -> dict[int, list[str]]:
    if not expert_ids:
        return {}
    rows = db.scalars(
        select(SchoolExpertRoleGrant).where(
            SchoolExpertRoleGrant.tenant_id == int(tenant_id),
            SchoolExpertRoleGrant.expert_id.in_(expert_ids),
            SchoolExpertRoleGrant.granted.is_(True),
        )
    ).all()
    result: dict[int, list[str]] = {}
    for row in rows:
        result.setdefault(int(row.expert_id), []).append(str(row.role_name))
    return result


# ── 引用资源候选 ──────────────────────────────────────────────────────────────

def list_skill_options(
    db: Session,
    tenant_id: int,
    *,
    q: Optional[str] = None,
    referenced_skill_id: Optional[int] = None,
):
    stmt = select(SkillPack).where(*_skill_visible_conditions(tenant_id))
    keyword = str(q or "").strip()
    if keyword:
        stmt = stmt.where(
            or_(
                SkillPack.name.ilike(f"%{keyword}%"),
                SkillPack.display_name.ilike(f"%{keyword}%"),
            )
        )
    rows = db.scalars(
        stmt.order_by(SkillPack.status.desc(), SkillPack.id.desc()).limit(200)
    ).all()
    return [
        {
            "id": int(row.id),
            "name": str(row.display_name or row.name),
            "version": str(row.version or ""),
            "import_label": (
                "导入成功"
                if str(row.status) == SKILL_STATUS_ENABLED
                else "待启用"
                if str(row.status) == "pending"
                else "已停用"
            ),
            "status_label": (
                "已启用" if str(row.status) == SKILL_STATUS_ENABLED else "已停用"
            ),
            "enabled": str(row.status) == SKILL_STATUS_ENABLED,
            "referenced": referenced_skill_id is not None
            and int(referenced_skill_id) == int(row.id),
        }
        for row in rows
    ]


def list_kb_options(
    db: Session,
    ctx,
    *,
    q: Optional[str] = None,
    referenced_kb_id: Optional[int] = None,
):
    stmt = select(KnowledgeBase).where(
        KnowledgeBase.is_deleted.is_(False),
        and_(*ctx.kb_read_conditions(KnowledgeBase)),
    )
    keyword = str(q or "").strip()
    if keyword:
        stmt = stmt.where(KnowledgeBase.name.ilike(f"%{keyword}%"))
    rows = db.scalars(stmt.order_by(KnowledgeBase.id.desc()).limit(200)).all()

    scope_ids = [int(row.scope_id) for row in rows if row.scope_id]
    org_names: dict[int, str] = {}
    if scope_ids:
        for org in db.scalars(
            select(OrgUnit).where(OrgUnit.id.in_(scope_ids))
        ).all():
            org_names[int(org.id)] = str(org.name)

    items = []
    for row in rows:
        scope_type = str(row.scope_type or "tenant")
        if row.scope_id and int(row.scope_id) in org_names:
            org_label = org_names[int(row.scope_id)]
        elif scope_type == "tenant":
            org_label = "全校"
        else:
            org_label = "—"
        items.append(
            {
                "id": int(row.id),
                "name": str(row.name),
                "org_label": org_label,
                "doc_count": int(row.doc_count or 0),
                "status_label": "已启用",
                "referenced": referenced_kb_id is not None
                and int(referenced_kb_id) == int(row.id),
            }
        )
    return items


# ── 角色开放（外部角色目录） ─────────────────────────────────────────────────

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
    db: Session, tenant_id: int, expert_id: int
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(SchoolExpertRoleGrant).where(
            SchoolExpertRoleGrant.tenant_id == int(tenant_id),
            SchoolExpertRoleGrant.expert_id == int(expert_id),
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


def grant_role(
    db: Session,
    tenant_id: int,
    expert_id: int,
    role_ref: str,
    *,
    actor_id: Optional[int] = None,
) -> dict[str, Any]:
    ref = str(role_ref or "").strip()
    role = model_role_directory.find_role(tenant_id, ref)
    if role is None:
        raise ExpertRoleNotInDirectoryError("角色不在当前角色目录中")
    row = db.scalar(
        select(SchoolExpertRoleGrant).where(
            SchoolExpertRoleGrant.tenant_id == int(tenant_id),
            SchoolExpertRoleGrant.expert_id == int(expert_id),
            SchoolExpertRoleGrant.role_ref == ref,
        )
    )
    if row is not None:
        row.role_name = role.name
        row.granted = True
        db.commit()
    else:
        row = SchoolExpertRoleGrant(
            tenant_id=int(tenant_id),
            expert_id=int(expert_id),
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
                select(SchoolExpertRoleGrant).where(
                    SchoolExpertRoleGrant.tenant_id == int(tenant_id),
                    SchoolExpertRoleGrant.expert_id == int(expert_id),
                    SchoolExpertRoleGrant.role_ref == ref,
                )
            )
            if row is None:
                raise
            row.role_name = role.name
            row.granted = True
            db.commit()
    return {"ref": ref, "name": role.name, "granted": True, "missing": False}


def revoke_role(db: Session, tenant_id: int, expert_id: int, role_ref: str) -> None:
    ref = str(role_ref or "").strip()
    row = db.scalar(
        select(SchoolExpertRoleGrant).where(
            SchoolExpertRoleGrant.tenant_id == int(tenant_id),
            SchoolExpertRoleGrant.expert_id == int(expert_id),
            SchoolExpertRoleGrant.role_ref == ref,
        )
    )
    if row is None:
        return
    row.granted = False
    db.commit()
