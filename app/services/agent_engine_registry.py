"""租户级 agent-engine 实例解析与管理。

引擎绑定键是 tenant_id + purpose：同一租户可以同时有 document 与 task 两行。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import secret_box
from app.core.config import settings
from app.models.agent_engine import (
    ENGINE_PURPOSE_DOCUMENT,
    ENGINE_PURPOSE_TASK,
    ENGINE_PURPOSES,
    AgentEngineInstance,
)
from app.models.tenant import Tenant

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentEngineTarget:
    """一次运行要用的引擎目标。instance_id=None 表示对应用途的全局配置。"""

    instance_id: Optional[int]
    base_url: str
    token: str
    agent_id: str


def _normalize_base_url(value: str) -> str:
    url = str(value or "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("引擎地址必须以 http:// 或 https:// 开头")
    return url


def _validate_purpose(purpose: str) -> str:
    value = (purpose or "").strip().lower()
    if value not in ENGINE_PURPOSES:
        raise ValueError(f"引擎用途仅支持 {' / '.join(ENGINE_PURPOSES)}")
    return value


def _default_agent_id(purpose: str) -> str:
    if purpose == ENGINE_PURPOSE_TASK:
        return settings.AGENT_TASK_AGENT_ID
    return settings.AGENT_ENGINE_AGENT_ID


def _target_from_row(
    row: AgentEngineInstance, purpose: str
) -> Optional[AgentEngineTarget]:
    if not row.enabled:
        return None
    try:
        token = secret_box.decrypt_secret(row.token_encrypted)
    except secret_box.SecretDecryptError:
        log.warning(
            "租户引擎令牌解密失败：tenant_id=%s purpose=%s instance_id=%s",
            row.tenant_id,
            purpose,
            row.id,
            exc_info=True,
        )
        return None
    return AgentEngineTarget(
        instance_id=row.id,
        base_url=_normalize_base_url(row.base_url),
        token=token,
        agent_id=(row.agent_id or _default_agent_id(purpose)),
    )


def target_for_instance(row: AgentEngineInstance) -> Optional[AgentEngineTarget]:
    """按实例行解析目标；供跨租户运维（共用引擎/平台超管）使用。"""
    return _target_from_row(row, row.purpose)


def resolve_target(
    db: Session, tenant_id: int, purpose: str = ENGINE_PURPOSE_DOCUMENT
) -> Optional[AgentEngineTarget]:
    """按租户 + 用途解析引擎；没有映射时回落到该用途的全局配置。

    映射存在但被停用 / 令牌损坏时返回 None，**不回落全局**，
    避免该租户悄悄使用其他租户或其他用途的实例。
    """
    purpose = _validate_purpose(purpose)
    row = db.scalar(
        select(AgentEngineInstance).where(
            AgentEngineInstance.tenant_id == tenant_id,
            AgentEngineInstance.purpose == purpose,
        )
    )
    if row is not None:
        return _target_from_row(row, purpose)

    if purpose == ENGINE_PURPOSE_TASK:
        if not settings.AGENT_TASK_ENGINE_URL:
            return None
        return AgentEngineTarget(
            instance_id=None,
            base_url=_normalize_base_url(settings.AGENT_TASK_ENGINE_URL),
            token=settings.AGENT_TASK_ENGINE_TOKEN,
            agent_id=settings.AGENT_TASK_AGENT_ID,
        )

    if not settings.AGENT_ENGINE_URL:
        return None
    return AgentEngineTarget(
        instance_id=None,
        base_url=_normalize_base_url(settings.AGENT_ENGINE_URL),
        token=settings.AGENT_ENGINE_TOKEN,
        agent_id=settings.AGENT_ENGINE_AGENT_ID,
    )


def resolve_task_target(
    db: Session, tenant_id: int
) -> Optional[AgentEngineTarget]:
    """解析通用任务引擎：优先租户 purpose=task 映射，其次全局任务引擎。"""
    return resolve_target(db, tenant_id, purpose=ENGINE_PURPOSE_TASK)


def list_instances(db: Session) -> list[AgentEngineInstance]:
    return list(
        db.scalars(
            select(AgentEngineInstance).order_by(
                AgentEngineInstance.tenant_id.asc(),
                AgentEngineInstance.purpose.asc(),
            )
        ).all()
    )


def get_instance(
    db: Session,
    tenant_id: int,
    purpose: str = ENGINE_PURPOSE_DOCUMENT,
) -> Optional[AgentEngineInstance]:
    purpose = _validate_purpose(purpose)
    return db.scalar(
        select(AgentEngineInstance).where(
            AgentEngineInstance.tenant_id == tenant_id,
            AgentEngineInstance.purpose == purpose,
        )
    )


def upsert_instance(
    db: Session,
    *,
    tenant_id: int,
    base_url: str,
    token: Optional[str],
    name: str = "",
    agent_id: Optional[str] = None,
    enabled: bool = True,
    purpose: str = ENGINE_PURPOSE_DOCUMENT,
) -> AgentEngineInstance:
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise ValueError("租户不存在")
    purpose = _validate_purpose(purpose)

    row = get_instance(db, tenant_id, purpose)
    normalized = _normalize_base_url(base_url)
    if row is None:
        if not token or not token.strip():
            raise ValueError("新建租户引擎必须提供引擎令牌")
        row = AgentEngineInstance(
            tenant_id=tenant_id,
            purpose=purpose,
            name=name.strip(),
            base_url=normalized,
            token_encrypted=secret_box.encrypt_secret(token.strip()),
            agent_id=(agent_id or "").strip() or None,
            enabled=enabled,
        )
        db.add(row)
    else:
        row.name = name.strip()
        row.base_url = normalized
        if token and token.strip():
            row.token_encrypted = secret_box.encrypt_secret(token.strip())
        row.agent_id = (agent_id or "").strip() or None
        row.enabled = enabled
    db.commit()
    db.refresh(row)
    return row


def delete_instance(
    db: Session,
    tenant_id: int,
    purpose: str = ENGINE_PURPOSE_DOCUMENT,
) -> bool:
    row = get_instance(db, tenant_id, purpose)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True
