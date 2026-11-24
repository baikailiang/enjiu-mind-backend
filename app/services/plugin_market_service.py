"""插件市场服务：索引读取、权限判定、安装记录与引擎任务编排。"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.agent_engine import ENGINE_PURPOSE_TASK, AgentEngineInstance
from app.models.plugin_market import (
    PLUGIN_SCOPE_GLOBAL,
    PLUGIN_SCOPE_SHARED,
    PLUGIN_SCOPE_TENANT,
    PLUGIN_STATUS_ACTIVE,
    PLUGIN_STATUS_INSTALLING,
    PLUGIN_STATUS_PENDING,
    PLUGIN_STATUS_REMOVED,
    PLUGIN_STATUS_REMOVING,
    PluginCatalogSnapshot,
    PluginInstallation,
)
from app.services import agent_engine_client, agent_engine_registry
from app.services.permission_service import PermissionContext

_ADMIN_ROLES = ("owner", "admin")

_INDEX_LOCK = threading.Lock()
_INDEX_CACHE: dict[str, Any] = {
    "path": "",
    "mtime": 0.0,
    "loaded_at": 0.0,
    "raw": "",
    "hash": "",
    "data": None,
}


class PluginMarketError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


# ── 索引 ────────────────────────────────────────────────────────────────

def _empty_index() -> dict[str, Any]:
    return {"format": 1, "title": {"zh": "插件目录"}, "plugins": []}


def reset_index_cache() -> None:
    """测试与索引热更新使用；生产无需调用。"""
    with _INDEX_LOCK:
        _INDEX_CACHE.update({
            "path": "", "mtime": 0.0, "loaded_at": 0.0,
            "raw": "", "hash": "", "data": None,
        })


def load_index(force: bool = False) -> tuple[dict[str, Any], str]:
    """读取审核索引；文件缺失按空目录处理，格式错误直接报错。"""

    if not settings.PLUGIN_MARKET_ENABLED:
        return _empty_index(), ""
    path = Path(settings.PLUGIN_INDEX_FILE)
    if not path.is_file():
        return _empty_index(), ""
    stat = path.stat()
    with _INDEX_LOCK:
        fresh = (
            not force
            and _INDEX_CACHE["data"] is not None
            and _INDEX_CACHE["path"] == str(path)
            and _INDEX_CACHE["mtime"] == stat.st_mtime
            and time.time() - _INDEX_CACHE["loaded_at"] < settings.PLUGIN_INDEX_REFRESH_S
        )
        if fresh:
            return _INDEX_CACHE["data"], _INDEX_CACHE["raw"]
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise PluginMarketError("index_invalid", "插件索引无法读取或不是合法 JSON", 500) from exc
        if not isinstance(data, dict) or data.get("format") != 1 \
                or not isinstance(data.get("plugins"), list):
            raise PluginMarketError("index_invalid", "插件索引格式不是 format 1", 500)
        _INDEX_CACHE.update({
            "path": str(path),
            "mtime": stat.st_mtime,
            "loaded_at": time.time(),
            "raw": raw,
            "hash": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "data": data,
        })
        return data, raw


def _text(value: Any, lang: str = "zh") -> str:
    if isinstance(value, dict):
        return str(value.get(lang) or value.get("en") or next(iter(value.values()), ""))
    return str(value or "")


def _version_key(entry: dict[str, Any]) -> tuple:
    raw = str(entry.get("version") or "")
    core, _, pre = raw.partition("-")
    nums: list[int] = []
    for part in core.split(".")[:3]:
        try:
            nums.append(int(part))
        except ValueError:
            nums.append(0)
    while len(nums) < 3:
        nums.append(0)
    return (*nums, 0 if pre else 1,
            entry.get("publishTimestamp") or entry.get("publish_timestamp") or 0)


def _pick_version(plugin: dict[str, Any], version: str = "") -> Optional[dict[str, Any]]:
    versions = [v for v in (plugin.get("versions") or []) if isinstance(v, dict)]
    if not versions:
        return None
    if version:
        for item in versions:
            if str(item.get("version")) == version:
                return item
        return None
    published = [v for v in versions if "-" not in str(v.get("version"))]
    return max(published or versions, key=_version_key)


def _category_titles(index: dict[str, Any]) -> dict[str, str]:
    raw = ((index.get("metadata") or {}).get("categories")) or {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): _text(value.get("title") if isinstance(value, dict) else value)
            for key, value in raw.items()}


def _plugin_card(index: dict[str, Any], plugin: dict[str, Any]) -> dict[str, Any]:
    metadata = plugin.get("metadata") if isinstance(plugin.get("metadata"), dict) else {}
    category = str(metadata.get("category") or "")
    titles = _category_titles(index)
    latest = _pick_version(plugin)
    versions = []
    for item in (plugin.get("versions") or []):
        if not isinstance(item, dict):
            continue
        versions.append({
            "version": str(item.get("version") or ""),
            "publish_timestamp": item.get("publishTimestamp"),
            "source": item.get("source") or {},
            "engines": item.get("engines") or {},
        })
    versions.sort(key=_version_key, reverse=True)
    source_types = sorted({
        str((item.get("source") or {}).get("type") or "npm") for item in versions
    })
    reasons: list[str] = []
    risk = "medium"
    if not versions:
        risk = "high"
        reasons.append("目录没有可用版本")
    else:
        if all("-" in item["version"] for item in versions):
            risk = "high"
            reasons.append("仅有预发布版本")
        if source_types == ["git"]:
            reasons.append("git 源固定 commit")
        elif source_types == ["npm"]:
            reasons.append("npm 包精确版本")
        else:
            reasons.append("混合 npm / git 来源")
    repository = plugin.get("repository") or {}
    if not repository.get("url") and not plugin.get("homepage"):
        risk = "high"
        reasons.append("未提供源码仓库或主页")
    if not reasons:
        reasons.append("第三方插件")
    return {
        "name": str(plugin.get("name") or ""),
        "title": _text(plugin.get("title")) or str(plugin.get("name") or ""),
        "description": _text(plugin.get("description")),
        "icon": str(plugin.get("icon") or ""),
        "author": str(plugin.get("author") or ""),
        "homepage": str(plugin.get("homepage") or ""),
        "repository": repository,
        "category": category,
        "category_title": titles.get(category, category),
        "latest_version": str((latest or {}).get("version") or ""),
        "versions": versions,
        "risk": risk,
        "risk_reasons": reasons,
        "source_types": source_types,
        "pinned": all(bool(item.get("source")) for item in versions) if versions else False,
    }


def search_catalog(keyword: str = "", category: str = "") -> dict[str, Any]:
    index, _ = load_index()
    titles = _category_titles(index)
    cards: list[dict[str, Any]] = []
    needle = (keyword or "").strip().lower()
    for plugin in index.get("plugins") or []:
        if not isinstance(plugin, dict):
            continue
        card = _plugin_card(index, plugin)
        if category and card["category"] != category:
            continue
        if needle:
            haystack = " ".join([
                card["name"], card["title"], card["description"], card["author"],
            ]).lower()
            if needle not in haystack:
                continue
        cards.append(card)
    return {
        "title": _text(index.get("title")) or "插件目录",
        "categories": [{"id": key, "title": title} for key, title in titles.items()],
        "plugins": cards,
    }


def _raw_plugin(name: str) -> dict[str, Any]:
    index, _ = load_index()
    for plugin in index.get("plugins") or []:
        if isinstance(plugin, dict) and str(plugin.get("name")) == name:
            return plugin
    raise PluginMarketError("not_found", "插件不存在", 404)


def get_plugin(name: str) -> dict[str, Any]:
    index, _ = load_index()
    return _plugin_card(index, _raw_plugin(name))


# ── 引擎与权限 ──────────────────────────────────────────────────────────

def _normalize(url: str) -> str:
    return str(url or "").strip().rstrip("/").lower()


def _shared_tenants(db: Session) -> dict[str, int]:
    rows = db.scalars(
        select(AgentEngineInstance).where(
            AgentEngineInstance.purpose == ENGINE_PURPOSE_TASK
        )
    ).all()
    grouped: dict[str, set[int]] = {}
    for row in rows:
        grouped.setdefault(_normalize(row.base_url), set()).add(row.tenant_id)
    return {key: len(value) for key, value in grouped.items()}


def _engine_permission(
    ctx: PermissionContext, row: Optional[AgentEngineInstance], shared: bool
) -> tuple[bool, str]:
    if ctx.is_superuser:
        return True, ""
    if row is None:
        return False, "global_engine"
    if row.tenant_id != ctx.tenant_id:
        return False, "other_tenant"
    if shared:
        return False, "shared_engine"
    if ctx.tenant_role in _ADMIN_ROLES:
        return True, ""
    return False, "not_admin"


def list_task_engines(db: Session, ctx: PermissionContext) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(AgentEngineInstance).where(
            AgentEngineInstance.purpose == ENGINE_PURPOSE_TASK
        ).order_by(AgentEngineInstance.tenant_id.asc())
    ).all()
    shared = _shared_tenants(db)
    visible = [row for row in rows
               if ctx.is_superuser or row.tenant_id == ctx.tenant_id]
    result: list[dict[str, Any]] = []
    for row in visible:
        is_shared = shared.get(_normalize(row.base_url), 1) > 1
        allowed, reason = _engine_permission(ctx, row, is_shared)
        result.append({
            "instance_id": row.id,
            "tenant_id": row.tenant_id,
            "name": row.name or f"任务引擎 #{row.id}",
            "base_url": row.base_url,
            "enabled": row.enabled,
            "scope": PLUGIN_SCOPE_SHARED if is_shared else PLUGIN_SCOPE_TENANT,
            "can_install": allowed and row.enabled,
            "deny_reason": reason,
        })
    if not result and settings.AGENT_TASK_ENGINE_URL:
        result.append({
            "instance_id": None,
            "tenant_id": None,
            "name": "全局任务引擎",
            "base_url": settings.AGENT_TASK_ENGINE_URL,
            "enabled": True,
            "scope": PLUGIN_SCOPE_GLOBAL,
            "can_install": ctx.is_superuser,
            "deny_reason": "" if ctx.is_superuser else "global_engine",
        })
    return result


def _global_task_target() -> agent_engine_registry.AgentEngineTarget:
    url = str(settings.AGENT_TASK_ENGINE_URL or "").strip().rstrip("/")
    if not url or not url.startswith(("http://", "https://")):
        raise PluginMarketError("engine_missing", "未配置全局任务引擎", 409)
    return agent_engine_registry.AgentEngineTarget(
        instance_id=None,
        base_url=url,
        token=settings.AGENT_TASK_ENGINE_TOKEN or "",
        agent_id=settings.AGENT_TASK_AGENT_ID,
    )


def resolve_install_target(
    db: Session, ctx: PermissionContext, engine_instance_id: Optional[int]
) -> tuple[AgentEngineInstance | None, agent_engine_registry.AgentEngineTarget, str]:
    if engine_instance_id is None:
        if not ctx.is_superuser:
            raise PluginMarketError("global_engine", "全局任务引擎仅平台超管可安装插件", 403)
        return None, _global_task_target(), PLUGIN_SCOPE_GLOBAL

    row = db.get(AgentEngineInstance, engine_instance_id)
    if row is None or row.purpose != ENGINE_PURPOSE_TASK:
        raise PluginMarketError("engine_missing", "任务引擎实例不存在", 404)
    if not row.enabled:
        raise PluginMarketError("engine_disabled", "任务引擎已停用", 409)
    shared = _shared_tenants(db).get(_normalize(row.base_url), 1) > 1
    allowed, reason = _engine_permission(ctx, row, shared)
    if not allowed:
        text = {
            "shared_engine": "该引擎被多个租户共用，仅平台超管可安装插件",
            "other_tenant": "无权操作其他租户的引擎",
            "not_admin": "需要组织管理员权限",
        }.get(reason, "无权安装插件")
        raise PluginMarketError(reason, text, 403)
    target = agent_engine_registry.target_for_instance(row)
    if target is None:
        raise PluginMarketError("engine_token", "引擎令牌不可用，请检查实例配置", 409)
    return row, target, PLUGIN_SCOPE_SHARED if shared else PLUGIN_SCOPE_TENANT


# ── 安装记录 ────────────────────────────────────────────────────────────

def _same_engine(db: Session, record: PluginInstallation, row: Optional[AgentEngineInstance]) -> bool:
    if row is None:
        return record.engine_instance_id is None
    return record.engine_instance_id == row.id


def serialize_installation(record: PluginInstallation) -> dict[str, Any]:
    return {
        "id": record.id,
        "tenant_id": record.tenant_id,
        "engine_instance_id": record.engine_instance_id,
        "engine_base_url": record.engine_base_url,
        "plugin_name": record.plugin_name,
        "version": record.version,
        "kind": record.kind,
        "source_type": record.source_type,
        "source_url": record.source_url,
        "source_commit": record.source_commit,
        "source_ref": record.source_ref,
        "install_scope": record.install_scope,
        "status": record.status,
        "stage": record.stage,
        "message": record.message or "",
        "rollback_version": record.rollback_version,
        "requested_by": record.requested_by,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "finished_at": record.finished_at.isoformat() if record.finished_at else None,
    }


def active_installations(
    db: Session, ctx: PermissionContext, engine_instance_id: Optional[int] = None
) -> list[PluginInstallation]:
    stmt = select(PluginInstallation).where(
        PluginInstallation.status == PLUGIN_STATUS_ACTIVE,
        PluginInstallation.tenant_id == ctx.tenant_id,
    )
    if engine_instance_id is not None:
        stmt = stmt.where(PluginInstallation.engine_instance_id == engine_instance_id)
    stmt = stmt.order_by(PluginInstallation.plugin_name.asc())
    return list(db.scalars(stmt).all())


def record_index_snapshot(db: Session, bundle_id: str = "") -> None:
    index, raw = load_index()
    if not raw:
        return
    digest = _INDEX_CACHE["hash"]
    latest = db.scalar(
        select(PluginCatalogSnapshot).order_by(PluginCatalogSnapshot.id.desc()).limit(1)
    )
    if latest is not None and latest.index_hash == digest:
        return
    db.add(PluginCatalogSnapshot(bundle_id=bundle_id, index_hash=digest, payload=raw))


def _source_ref(name: str, version: dict[str, Any]) -> dict[str, str]:
    source = version.get("source") if isinstance(version.get("source"), dict) else {}
    kind = str(source.get("type") or "npm")
    if kind == "git":
        url = str(source.get("url") or "")
        commit = str(source.get("commit") or "")
        path = str(source.get("path") or "")
        ref = f"{url}#{commit}" + (f"&path:/{path}" if path else "")
        return {"type": kind, "ref": ref, "url": url, "commit": commit}
    return {"type": "npm", "ref": f"{name}@{version.get('version')}",
            "url": "", "commit": ""}


def _dispatch(db: Session, record: PluginInstallation) -> None:
    from app.tasks.plugin_tasks import run_plugin_job

    try:
        async_result = run_plugin_job.delay(record.id)
    except Exception as exc:  # noqa: BLE001 - 队列不可用时不能留下 pending 脏记录
        record.status = PLUGIN_STATUS_FAILED
        record.stage = "failed"
        record.message = "任务队列不可用，请稍后重试"
        record.finished_at = datetime.utcnow()
        db.commit()
        raise PluginMarketError("queue_unavailable", "任务队列不可用，请稍后重试", 503) from exc
    record.task_id = async_result.id
    db.commit()
    db.refresh(record)


def start_install(
    db: Session,
    ctx: PermissionContext,
    *,
    plugin_name: str,
    version: str,
    engine_instance_id: Optional[int],
) -> PluginInstallation:
    plugin = _raw_plugin(plugin_name)
    chosen = _pick_version(plugin, version)
    if chosen is None:
        raise PluginMarketError("version_not_found", "索引中没有该版本", 404)
    row, target, scope = resolve_install_target(db, ctx, engine_instance_id)

    active = db.scalars(
        select(PluginInstallation).where(
            PluginInstallation.status.in_((PLUGIN_STATUS_ACTIVE, PLUGIN_STATUS_PENDING,
                                           PLUGIN_STATUS_INSTALLING,
                                           PLUGIN_STATUS_REMOVING)),
            PluginInstallation.plugin_name == plugin_name,
        )
    ).all()
    for record in active:
        if _same_engine(db, record, row):
            if record.status == PLUGIN_STATUS_ACTIVE:
                raise PluginMarketError("already_installed", "该插件已安装", 409)
            raise PluginMarketError("busy", "该插件正在处理中，请稍后刷新", 409)

    source = _source_ref(plugin_name, chosen)
    record = PluginInstallation(
        tenant_id=ctx.tenant_id,
        engine_instance_id=row.id if row is not None else None,
        engine_base_url=target.base_url,
        plugin_name=plugin_name,
        version=str(chosen.get("version") or ""),
        kind="install",
        source_type=source["type"],
        source_ref=source["ref"],
        source_url=source["url"],
        source_commit=source["commit"],
        install_scope=scope,
        status=PLUGIN_STATUS_PENDING,
        stage="pending",
        requested_by=ctx.user_id,
        approved_by=ctx.user_id,
    )
    record_index_snapshot(db)
    db.add(record)
    db.commit()
    db.refresh(record)
    _dispatch(db, record)
    return record


def start_uninstall(
    db: Session,
    ctx: PermissionContext,
    *,
    plugin_name: str,
    engine_instance_id: Optional[int],
) -> PluginInstallation:
    row, target, scope = resolve_install_target(db, ctx, engine_instance_id)
    candidates = db.scalars(
        select(PluginInstallation).where(
            PluginInstallation.status == PLUGIN_STATUS_ACTIVE,
            PluginInstallation.plugin_name == plugin_name,
            PluginInstallation.tenant_id == ctx.tenant_id,
        ).order_by(PluginInstallation.id.desc())
    ).all()
    active = next((item for item in candidates if _same_engine(db, item, row)), None)
    if active is None:
        raise PluginMarketError("not_installed", "该插件未安装", 404)

    record = PluginInstallation(
        tenant_id=ctx.tenant_id,
        engine_instance_id=row.id if row is not None else None,
        engine_base_url=target.base_url,
        plugin_name=plugin_name,
        version=active.version,
        kind="uninstall",
        source_type=active.source_type,
        source_ref=active.source_ref,
        source_url=active.source_url,
        source_commit=active.source_commit,
        install_scope=scope,
        status=PLUGIN_STATUS_PENDING,
        stage="pending",
        rollback_version=active.version,
        requested_by=ctx.user_id,
        approved_by=ctx.user_id,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    _dispatch(db, record)
    return record


def get_installation(db: Session, ctx: PermissionContext, record_id: int) -> PluginInstallation:
    record = db.get(PluginInstallation, record_id)
    if record is None or (record.tenant_id != ctx.tenant_id and not ctx.is_superuser):
        raise PluginMarketError("not_found", "安装任务不存在", 404)
    return record


# ── Celery 侧辅助 ───────────────────────────────────────────────────────

FRIENDLY_ERRORS = {
    "source_unreachable": "插件源不可达，请检查内网 registry 后重试",
    "version_not_found": "插件源上找不到该版本",
    "incompatible": "该插件与当前引擎版本不兼容",
    "pnpm_missing": "引擎缺少 pnpm，无法安装插件",
    "dsh_missing": "引擎找不到 dsh，无法安装插件",
    "timeout": "安装超时，已终止；引擎已恢复原状态",
    "runs_busy": "引擎仍有任务在运行，本次安装已取消，引擎未做改动",
    "busy": "引擎正在执行另一个插件任务，请稍后重试",
    "not_installed": "该插件未安装",
    "rollback_failed": "安装失败且自动回滚未完成，请联系平台管理员检查引擎",
    "unsupported": "当前引擎不支持插件安装",
}


def friendly_error(code: str) -> str:
    return FRIENDLY_ERRORS.get(code, "安装失败，请稍后重试或联系平台管理员")


def resolve_record_target(
    db: Session, record: PluginInstallation
) -> agent_engine_registry.AgentEngineTarget:
    if record.engine_instance_id is not None:
        row = db.get(AgentEngineInstance, record.engine_instance_id)
        target = agent_engine_registry.target_for_instance(row) if row is not None else None
    else:
        target = _global_task_target()
    if target is None:
        raise PluginMarketError("engine_missing", "任务引擎不可用", 409)
    return target


def mark_previous_active_removed(db: Session, record: PluginInstallation) -> None:
    rows = db.scalars(
        select(PluginInstallation).where(
            PluginInstallation.status == PLUGIN_STATUS_ACTIVE,
            PluginInstallation.plugin_name == record.plugin_name,
        )
    ).all()
    for row in rows:
        if row.id == record.id:
            continue
        if row.engine_instance_id == record.engine_instance_id:
            row.status = PLUGIN_STATUS_REMOVED
            row.message = f"已卸载（任务 #{record.id}）"
