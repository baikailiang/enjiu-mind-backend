"""学校只读连接器：配置 CRUD、真实接入测试、角色开放。

独立功能切片：不读取项目里的 roles / tenant_members；角色清单来自
`model_role_directory`（与模型授权共用同一个外部学校角色源）。
"""
import ipaddress
import logging
import socket
import time
from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.school_connector import (
    CONNECTOR_TYPE_READONLY,
    SchoolConnector,
    SchoolConnectorRoleGrant,
)
from app.services import model_role_directory

log = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 5.0

#: 本机 DNS 代理会把外网域名解析到 198.18.0.0/15（基准测试保留段）。
#: 该网段不是 RFC1918 内网，放行它才能让本机的真实接入测试走出去。
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")


class ConnectorValidationError(ValueError):
    """配置不合法 / 重名 / 地址不允许访问。"""


class ConnectorNotFoundError(LookupError):
    """连接器不存在或不属于本租户。"""


class ConnectorRoleNotInDirectoryError(ValueError):
    """角色目录里没有这个角色，不能新开放。"""


# ── 基础读写 ──────────────────────────────────────────────────────────────────

def list_connectors(db: Session, tenant_id: int, *, q: Optional[str] = None):
    stmt = select(SchoolConnector).where(SchoolConnector.tenant_id == int(tenant_id))
    keyword = str(q or "").strip()
    if keyword:
        stmt = stmt.where(SchoolConnector.name.ilike(f"%{keyword}%"))
    return db.scalars(stmt.order_by(SchoolConnector.id.desc())).all()


def get_connector(
    db: Session, tenant_id: int, connector_id: int
) -> Optional[SchoolConnector]:
    return db.scalar(
        select(SchoolConnector).where(
            SchoolConnector.id == int(connector_id),
            SchoolConnector.tenant_id == int(tenant_id),
        )
    )


def get_or_404(db: Session, tenant_id: int, connector_id: int) -> SchoolConnector:
    record = get_connector(db, tenant_id, connector_id)
    if record is None:
        raise ConnectorNotFoundError("连接器不存在")
    return record


def _normalize_url(url: str) -> str:
    value = str(url or "").strip()
    if not value:
        raise ConnectorValidationError("请输入登记地址")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConnectorValidationError(
            "请输入包含协议的完整地址，例如以 https:// 开头"
        )
    return value


def create_connector(
    db: Session,
    tenant_id: int,
    *,
    name: str,
    url: str,
    credential: Optional[str] = None,
) -> SchoolConnector:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ConnectorValidationError("请输入接口名称")
    clean_url = _normalize_url(url)
    if db.scalar(
        select(SchoolConnector).where(
            SchoolConnector.tenant_id == int(tenant_id),
            SchoolConnector.name == clean_name,
        )
    ) is not None:
        raise ConnectorValidationError(f"接口名称「{clean_name}」已存在")
    record = SchoolConnector(
        tenant_id=int(tenant_id),
        name=clean_name,
        connector_type=CONNECTOR_TYPE_READONLY,
        url=clean_url,
        credential=(credential or "").strip() or None,
    )
    db.add(record)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConnectorValidationError(f"接口名称「{clean_name}」已存在") from exc
    db.refresh(record)
    return record


def update_connector(
    db: Session,
    record: SchoolConnector,
    *,
    name: Optional[str],
    url: Optional[str],
    credential: Optional[str],
) -> SchoolConnector:
    if name is not None:
        clean_name = name.strip()
        if not clean_name:
            raise ConnectorValidationError("请输入接口名称")
        if clean_name != record.name and db.scalar(
            select(SchoolConnector).where(
                SchoolConnector.tenant_id == int(record.tenant_id),
                SchoolConnector.name == clean_name,
                SchoolConnector.id != record.id,
            )
        ) is not None:
            raise ConnectorValidationError(f"接口名称「{clean_name}」已存在")
        record.name = clean_name
    if url is not None:
        record.url = _normalize_url(url)
    # 留空 = 保留已保存凭据
    if credential is not None and credential.strip():
        record.credential = credential.strip()
    db.commit()
    db.refresh(record)
    return record


def set_enabled(
    db: Session, record: SchoolConnector, enabled: bool
) -> SchoolConnector:
    record.enabled = bool(enabled)
    db.commit()
    db.refresh(record)
    return record


# ── 真实接入测试 ──────────────────────────────────────────────────────────────

def _assert_public_url(url: str) -> None:
    """拒绝内网/回环/保留地址，避免把接入测试变成 SSRF 工具。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ConnectorValidationError("请输入包含协议的完整地址，例如以 https:// 开头")
    host = parsed.hostname
    if not host:
        raise ConnectorValidationError("请输入包含主机的完整地址")
    if host.lower() in ("localhost",):
        raise ConnectorValidationError("不允许测试本机地址")
    try:
        infos = socket.getaddrinfo(
            host, parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror as exc:
        raise ConnectorValidationError("无法解析该地址的主机名") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip in _BENCHMARK_NET:
            continue
        if not ip.is_global:
            raise ConnectorValidationError("不允许测试内网或保留地址")


def test_connector(db: Session, record: SchoolConnector) -> dict[str, Any]:
    """真实发起一次 GET 请求并记录结果。"""
    started = time.perf_counter()
    success = False
    http_status: Optional[int] = None
    message = ""
    try:
        _assert_public_url(record.url)
        headers = {
            "User-Agent": "EnjiuConnectorProbe/1.0",
            "Accept": "application/json, */*",
        }
        if record.credential:
            headers["Authorization"] = f"Bearer {record.credential}"
        with httpx.Client(
            timeout=PROBE_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            response = client.get(record.url, headers=headers)
        http_status = int(response.status_code)
        success = 200 <= http_status < 400
        message = f"HTTP {http_status}"
    except ConnectorValidationError as exc:
        message = str(exc)
    except httpx.TimeoutException:
        message = f"请求超时（{int(PROBE_TIMEOUT_SECONDS)} 秒）"
    except httpx.HTTPError as exc:
        message = f"请求失败：{type(exc).__name__}"

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    record.last_test_success = success
    record.last_test_message = message[:500]
    record.last_tested_at = datetime.now()
    db.commit()
    db.refresh(record)
    log.info(
        "connector test: tenant=%s id=%s success=%s status=%s message=%s",
        record.tenant_id, record.id, success, http_status, message,
    )
    return {
        "success": success,
        "http_status": http_status,
        "latency_ms": elapsed_ms,
        "message": message,
        "tested_at": record.last_tested_at.isoformat() if record.last_tested_at else None,
    }


# ── 角色开放（与模型授权同一套外部角色目录） ─────────────────────────────────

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
    db: Session, tenant_id: int, connector_id: int
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(SchoolConnectorRoleGrant).where(
            SchoolConnectorRoleGrant.tenant_id == int(tenant_id),
            SchoolConnectorRoleGrant.connector_id == int(connector_id),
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
    connector_id: int,
    role_ref: str,
    *,
    actor_id: Optional[int] = None,
) -> dict[str, Any]:
    ref = str(role_ref or "").strip()
    role = model_role_directory.find_role(tenant_id, ref)
    if role is None:
        raise ConnectorRoleNotInDirectoryError("角色不在当前角色目录中")
    row = db.scalar(
        select(SchoolConnectorRoleGrant).where(
            SchoolConnectorRoleGrant.tenant_id == int(tenant_id),
            SchoolConnectorRoleGrant.connector_id == int(connector_id),
            SchoolConnectorRoleGrant.role_ref == ref,
        )
    )
    if row is not None:
        row.role_name = role.name
        row.granted = True
        db.commit()
    else:
        row = SchoolConnectorRoleGrant(
            tenant_id=int(tenant_id),
            connector_id=int(connector_id),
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
                select(SchoolConnectorRoleGrant).where(
                    SchoolConnectorRoleGrant.tenant_id == int(tenant_id),
                    SchoolConnectorRoleGrant.connector_id == int(connector_id),
                    SchoolConnectorRoleGrant.role_ref == ref,
                )
            )
            if row is None:
                raise
            row.role_name = role.name
            row.granted = True
            db.commit()
    return {"ref": ref, "name": role.name, "granted": True, "missing": False}


def revoke_role(db: Session, tenant_id: int, connector_id: int, role_ref: str) -> None:
    ref = str(role_ref or "").strip()
    row = db.scalar(
        select(SchoolConnectorRoleGrant).where(
            SchoolConnectorRoleGrant.tenant_id == int(tenant_id),
            SchoolConnectorRoleGrant.connector_id == int(connector_id),
            SchoolConnectorRoleGrant.role_ref == ref,
        )
    )
    if row is None:
        return
    row.granted = False
    db.commit()


def granted_role_names_map(
    db: Session, tenant_id: int, connector_ids: list[int]
) -> dict[int, list[str]]:
    if not connector_ids:
        return {}
    rows = db.scalars(
        select(SchoolConnectorRoleGrant).where(
            SchoolConnectorRoleGrant.tenant_id == int(tenant_id),
            SchoolConnectorRoleGrant.connector_id.in_(connector_ids),
            SchoolConnectorRoleGrant.granted.is_(True),
        )
    ).all()
    result: dict[int, list[str]] = {}
    for row in rows:
        result.setdefault(int(row.connector_id), []).append(str(row.role_name))
    return result
