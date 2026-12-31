"""从企业端同步授权给本校的 AI 模型（平台模型 + 租户授权短租约）。"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.ai_model import (
    DEPLOY_TYPE_CLOUD,
    MODEL_TYPES,
    PLATFORM_TENANT_ID,
    AiModel,
)
from app.models.ai_model_access import (
    ACCESS_STATUS_AUTHORIZED,
    ACCESS_STATUS_REVOKED,
    ModelTenantAccess,
)
from app.models.school_model_sync import SchoolModelSyncState
from app.models.tenant import Tenant
from app.services import enterprise_pool_client

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now()


def _sync_state(db: Session, tenant_id: int) -> SchoolModelSyncState:
    state = db.get(SchoolModelSyncState, int(tenant_id))
    if state is None:
        state = SchoolModelSyncState(tenant_id=int(tenant_id), revision=0, last_error="")
        db.add(state)
    return state


def _synced_access_rows(db: Session, tenant_id: int) -> list[tuple[ModelTenantAccess, AiModel]]:
    rows = db.execute(
        select(ModelTenantAccess, AiModel)
        .join(AiModel, AiModel.id == ModelTenantAccess.model_id)
        .where(
            ModelTenantAccess.tenant_id == int(tenant_id),
            AiModel.tenant_id == PLATFORM_TENANT_ID,
            AiModel.external_model_id.is_not(None),
        )
    ).all()
    return [(access, model) for access, model in rows]


def _revoke_synced_access(
    db: Session,
    rows: list[tuple[ModelTenantAccess, AiModel]],
    remark: str,
) -> None:
    for access, _model in rows:
        access.status = ACCESS_STATUS_REVOKED
        access.lease_expires_at = None
        access.remark = remark


def sync_tenant(
    db: Session,
    tenant_id: int,
    *,
    timeout: float | None = 2.0,
) -> bool:
    """同步一个本地学校租户的企业模型与短租约。返回是否成功拿到企业端响应。"""
    if not enterprise_pool_client.configured():
        return False
    state = _sync_state(db, int(tenant_id))
    since = int(state.revision or 0)
    try:
        payload = enterprise_pool_client.list_models(since=since, timeout=timeout)
    except HTTPException as exc:
        if exc.status_code in (401, 403):
            rows = _synced_access_rows(db, tenant_id)
            _revoke_synced_access(rows, "企业端接入凭证失效或租户不可用")
            state.revision = 0
            state.last_error = str(exc.detail)[:500]
            state.last_synced_at = _now()
            db.commit()
            log.warning("同步企业模型被拒绝 tenant=%s：%s", tenant_id, exc.detail)
        else:
            state.last_error = str(exc.detail)[:500]
            db.commit()
            log.warning("同步企业模型失败 tenant=%s：%s", tenant_id, exc.detail)
        return False
    except Exception as exc:  # noqa: BLE001
        state.last_error = str(exc)[:500]
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        log.warning("同步企业模型异常 tenant=%s：%s", tenant_id, exc)
        return False

    try:
        revision = int(payload.get("revision") or 0)
        changed = bool(payload.get("changed"))
        lease_seconds_value = payload.get("leaseSeconds")
        try:
            lease_seconds = int(lease_seconds_value if lease_seconds_value is not None else settings.ENTERPRISE_MODEL_LEASE_SECONDS)
        except (TypeError, ValueError):
            lease_seconds = int(settings.ENTERPRISE_MODEL_LEASE_SECONDS)
        lease_seconds = max(10, min(300, lease_seconds))
        now = _now()
        lease_until = now + timedelta(seconds=lease_seconds)

        if changed:
            items = payload.get("items")
            if not isinstance(items, list):
                raise ValueError("企业端模型同步返回格式无效")
            seen: set[str] = set()
            for item in items:
                if not isinstance(item, dict):
                    continue
                external_id = str(item.get("enterpriseModelId") or "").strip()[:64]
                name = str(item.get("name") or "").strip()[:64]
                model_type = str(item.get("modelType") or "llm").strip()
                vendor = str(item.get("vendor") or "").strip()[:32]
                model_name = str(item.get("modelName") or name).strip()[:128]
                api_base = str(item.get("apiBase") or "").strip()[:255]
                if not external_id or not name or model_type not in MODEL_TYPES or not model_name or not api_base:
                    log.warning("跳过无效企业模型同步项 tenant=%s id=%s", tenant_id, external_id)
                    continue
                raw_dimension = item.get("dimension")
                dimension: int | None = None
                if isinstance(raw_dimension, int) and not isinstance(raw_dimension, bool) and 1 <= raw_dimension <= 32768:
                    dimension = raw_dimension
                api_key = str(item.get("apiKey") or "")
                enabled = bool(item.get("enabled", True))
                deploy_type = str(item.get("deployType") or DEPLOY_TYPE_CLOUD)[:16] or DEPLOY_TYPE_CLOUD

                model = db.scalar(
                    select(AiModel).where(
                        AiModel.tenant_id == PLATFORM_TENANT_ID,
                        AiModel.external_model_id == external_id,
                    )
                )
                if model is None:
                    model = AiModel(
                        tenant_id=PLATFORM_TENANT_ID,
                        owner_id=None,
                        external_model_id=external_id,
                        name=name,
                        model_type=model_type,
                        deploy_type=deploy_type,
                        vendor=vendor,
                        model_name=model_name,
                        api_base=api_base,
                        api_key=api_key,
                        dimension=dimension,
                        is_default=False,
                        enabled=enabled,
                        remark="企业端同步",
                    )
                    db.add(model)
                    db.flush()
                else:
                    model.name = name
                    model.model_type = model_type
                    model.deploy_type = deploy_type
                    model.vendor = vendor
                    model.model_name = model_name
                    model.api_base = api_base
                    model.api_key = api_key
                    model.dimension = dimension
                    model.enabled = enabled
                    if not model.remark:
                        model.remark = "企业端同步"

                access = db.scalar(
                    select(ModelTenantAccess).where(
                        ModelTenantAccess.tenant_id == int(tenant_id),
                        ModelTenantAccess.model_id == model.id,
                    )
                )
                if access is None:
                    access = ModelTenantAccess(
                        tenant_id=int(tenant_id),
                        model_id=int(model.id),
                        school_enabled=True,
                        status=ACCESS_STATUS_AUTHORIZED,
                        expires_at=None,
                        lease_expires_at=lease_until,
                        remark="企业端同步",
                        granted_by=0,
                    )
                    db.add(access)
                else:
                    access.status = ACCESS_STATUS_AUTHORIZED
                    access.expires_at = None
                    access.lease_expires_at = lease_until
                    if not access.remark or access.remark in (
                        "企业端同步",
                        "企业端已撤回授权",
                        "企业端已撤回或模型不可用",
                        "企业端接入凭证失效或租户不可用",
                    ):
                        access.remark = "企业端同步"
                seen.add(external_id)

            rows = _synced_access_rows(db, tenant_id)
            for access, model in rows:
                if str(model.external_model_id or "") not in seen:
                    access.status = ACCESS_STATUS_REVOKED
                    access.lease_expires_at = None
                    access.remark = "企业端已撤回或模型不可用"
        else:
            rows = _synced_access_rows(db, tenant_id)
            for access, _model in rows:
                if access.status == ACCESS_STATUS_AUTHORIZED:
                    access.lease_expires_at = lease_until

        state.revision = revision
        state.last_synced_at = now
        state.last_error = ""
        db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.warning("应用企业模型同步结果失败 tenant=%s：%s", tenant_id, exc)
        return False


def primary_tenant_id(db: Session) -> int | None:
    """学校后端部署对应的主学校租户：默认租户优先，其次最小 id。"""
    value = db.scalar(
        select(Tenant.id).where(Tenant.is_default.is_(True)).order_by(Tenant.id).limit(1)
    )
    if value is None:
        value = db.scalar(select(func.min(Tenant.id)))
    return int(value) if value is not None else None


def sync_all_tenants() -> None:
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as db:
            tenant_id = primary_tenant_id(db)
            if tenant_id is not None:
                sync_tenant(db, tenant_id)
    except Exception:  # noqa: BLE001
        log.exception("企业模型同步任务失败")


def ensure_synced(db: Session, tenant_id: int, *, force: bool = True) -> None:
    """模型页面读取前触发同步；force=True 时忽略本地 TTL。"""
    if not enterprise_pool_client.configured():
        return
    primary = primary_tenant_id(db)
    if primary is not None and int(tenant_id) != primary:
        return
    state = db.get(SchoolModelSyncState, int(tenant_id))
    if not force and state is not None and state.last_synced_at is not None:
        elapsed = (_now() - state.last_synced_at).total_seconds()
        if 0 <= elapsed < 1.0:
            return
    try:
        sync_tenant(db, int(tenant_id), timeout=2.0)
    except Exception:  # noqa: BLE001
        db.rollback()
        log.exception("企业模型页面同步失败 tenant=%s", tenant_id)
