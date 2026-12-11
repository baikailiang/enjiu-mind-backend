"""模型 × 角色 使用授权的读写。

独立切片：只维护 `model_role_grants`，不读取项目里的 roles / tenant_members，
也不参与任何运行时模型解析。角色清单来自 `model_role_directory`。
"""
import logging
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.ai_model import PLATFORM_TENANT_ID
from app.models.ai_model_access import ACCESS_STATUS_AUTHORIZED
from app.models.model_role_grant import ModelRoleGrant
from app.services import ai_model_service, model_role_directory

log = logging.getLogger(__name__)


class RoleNotInDirectoryError(ValueError):
    """目录里没有这个角色，不能新授权。"""


class ModelNotGrantableError(ValueError):
    """模型当前状态不允许开放角色（如企业授权失效）。"""


def _dedupe_roles(tenant_id: int) -> list[model_role_directory.DirectoryRole]:
    """目录去重：同一个 ref 只保留第一条。"""
    seen: set[str] = set()
    roles: list[model_role_directory.DirectoryRole] = []
    for role in model_role_directory.list_roles(tenant_id):
        ref = str(role.ref or "").strip()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        roles.append(
            model_role_directory.DirectoryRole(
                ref=ref, name=str(role.name or "")
            )
        )
    return roles


def list_grants(db: Session, tenant_id: int, model_id: int) -> list[dict[str, Any]]:
    """目录 + 已授权记录合并。

    - 目录里的角色在前，名称以目录为准；
    - 有记录（已授权或已撤回）但目录里没有的角色追加在后面，
      用名称快照兜底并标 `missing`。
    """
    rows = db.scalars(
        select(ModelRoleGrant).where(
            ModelRoleGrant.tenant_id == int(tenant_id),
            ModelRoleGrant.model_id == int(model_id),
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


def model_allows_grant(db: Session, record, tenant_id: int) -> bool:
    """模型当前是否允许开放角色。

    本校模型随时可授权（学校启停不影响角色授权）；企业模型要求授权有效。
    """
    if int(record.tenant_id or 0) != PLATFORM_TENANT_ID:
        return True
    status, expires_at, _remark, _school_enabled = (
        ai_model_service.platform_access_status(db, int(record.id), int(tenant_id))
    )
    return status == ACCESS_STATUS_AUTHORIZED


def grant(
    db: Session,
    tenant_id: int,
    model_id: int,
    role_ref: str,
    *,
    actor_id: Optional[int] = None,
) -> dict[str, Any]:
    """授权（幂等）。重复授权刷新名称快照。"""
    ref = str(role_ref or "").strip()
    role = model_role_directory.find_role(tenant_id, ref)
    if role is None:
        raise RoleNotInDirectoryError("角色不在当前角色目录中")

    row = db.scalar(
        select(ModelRoleGrant).where(
            ModelRoleGrant.tenant_id == int(tenant_id),
            ModelRoleGrant.model_id == int(model_id),
            ModelRoleGrant.role_ref == ref,
        )
    )
    if row is not None:
        row.role_name = role.name
        row.granted = True
        db.commit()
    else:
        row = ModelRoleGrant(
            tenant_id=int(tenant_id),
            model_id=int(model_id),
            role_ref=ref,
            role_name=role.name,
            granted=True,
            granted_by=actor_id,
        )
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            # 并发下另一请求先插入：按已授权处理，并刷新名称快照
            db.rollback()
            row = db.scalar(
                select(ModelRoleGrant).where(
                    ModelRoleGrant.tenant_id == int(tenant_id),
                    ModelRoleGrant.model_id == int(model_id),
                    ModelRoleGrant.role_ref == ref,
                )
            )
            if row is None:
                raise
            row.role_name = role.name
            row.granted = True
            db.commit()

    log.info(
        "model role grant: tenant=%s model=%s role_ref=%s role_name=%s actor=%s",
        tenant_id, model_id, ref, role.name, actor_id,
    )
    return {"ref": ref, "name": role.name, "granted": True, "missing": False}


def revoke(db: Session, tenant_id: int, model_id: int, role_ref: str) -> None:
    """撤回（幂等）：保留记录并置为未授权；不存在也按成功处理。"""
    ref = str(role_ref or "").strip()
    row = db.scalar(
        select(ModelRoleGrant).where(
            ModelRoleGrant.tenant_id == int(tenant_id),
            ModelRoleGrant.model_id == int(model_id),
            ModelRoleGrant.role_ref == ref,
        )
    )
    if row is None:
        log.info(
            "model role revoke no-op: tenant=%s model=%s role_ref=%s",
            tenant_id, model_id, ref,
        )
        return
    row.granted = False
    db.commit()
    log.info(
        "model role revoke: tenant=%s model=%s role_ref=%s",
        tenant_id, model_id, ref,
    )


def cleanup_for_model(db: Session, model_id: int) -> None:
    """模型删除时清理其全部学校的授权行（服务层调用）。"""
    for row in db.scalars(
        select(ModelRoleGrant).where(ModelRoleGrant.model_id == int(model_id))
    ).all():
        db.delete(row)
