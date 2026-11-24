"""AI 安全策略：平台基线 + 租户 + 智能体覆盖，只允许逐层收紧。"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.capture import UserCaptureSettings
from app.models.security_policy import (
    SECURITY_SCOPE_AGENT,
    SECURITY_SCOPE_ENGINE_AGENT,
    SECURITY_SCOPE_TENANT,
    SecurityPolicy,
    SecurityPolicyAudit,
)

log = logging.getLogger(__name__)

_DEFAULT = {
    "tools": {"allow": [], "deny": []},
    "mcp_servers": {"allow": [], "deny": []},
    "execution": {"shell": True, "editor": True, "subagent": True},
    "read_only": False,
    "write_scopes": [],
    "network": {"mode": "server-default", "allow_hosts": []},
    "approval": {"required_for": [], "timeout_s": 300},
    "limits": {"timeout_s": None, "max_turns": None, "max_tokens_budget": None},
    "memory": {"recall": True, "capture": True},
}
_NETWORK_MODES = ("server-default", "whitelist", "deny")
_NETWORK_ORDER = {"server-default": 0, "whitelist": 1, "deny": 2}


class PolicyError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _bool(value: Any, default: bool) -> bool:
    return default if value is None else bool(value)


def _optional_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize(payload: dict[str, Any] | None, *, base: dict[str, Any] | None = None) -> dict[str, Any]:
    data = payload if isinstance(payload, dict) else {}
    result = copy.deepcopy(base) if base else copy.deepcopy(_DEFAULT)
    if "tools" in data and isinstance(data["tools"], dict):
        tools = data["tools"]
        if "allow" in tools:
            result["tools"]["allow"] = _list(tools.get("allow"))
        if "deny" in tools:
            result["tools"]["deny"] = _list(tools.get("deny"))
    if "mcp_servers" in data and isinstance(data["mcp_servers"], dict):
        servers = data["mcp_servers"]
        if "allow" in servers:
            result["mcp_servers"]["allow"] = _list(servers.get("allow"))
        if "deny" in servers:
            result["mcp_servers"]["deny"] = _list(servers.get("deny"))
    if "execution" in data and isinstance(data["execution"], dict):
        execution = data["execution"]
        for key in ("shell", "editor", "subagent"):
            if key in execution:
                result["execution"][key] = _bool(execution.get(key), True)
    if "read_only" in data:
        result["read_only"] = bool(data.get("read_only"))
    if "write_scopes" in data:
        result["write_scopes"] = _list(data.get("write_scopes"))
    if "network" in data and isinstance(data["network"], dict):
        network = data["network"]
        if "mode" in network:
            mode = str(network.get("mode") or "").strip().lower()
            result["network"]["mode"] = mode if mode in _NETWORK_MODES else "server-default"
        if "allow_hosts" in network:
            result["network"]["allow_hosts"] = _list(network.get("allow_hosts"))
    if "approval" in data and isinstance(data["approval"], dict):
        approval = data["approval"]
        if "required_for" in approval:
            result["approval"]["required_for"] = _list(approval.get("required_for"))
        if "timeout_s" in approval:
            result["approval"]["timeout_s"] = _optional_int(approval.get("timeout_s")) or 300
    if "limits" in data and isinstance(data["limits"], dict):
        limits = data["limits"]
        for key in ("timeout_s", "max_turns", "max_tokens_budget"):
            if key in limits:
                result["limits"][key] = _optional_int(limits.get(key))
    if "memory" in data and isinstance(data["memory"], dict):
        memory = data["memory"]
        for key in ("recall", "capture"):
            if key in memory:
                result["memory"][key] = _bool(memory.get(key), True)
    return result


def canonical(policy: dict[str, Any]) -> str:
    data = copy.deepcopy(policy)
    data["tools"]["allow"] = sorted(data["tools"]["allow"])
    data["tools"]["deny"] = sorted(data["tools"]["deny"])
    data["mcp_servers"]["allow"] = sorted(data["mcp_servers"]["allow"])
    data["mcp_servers"]["deny"] = sorted(data["mcp_servers"]["deny"])
    data["write_scopes"] = sorted(data["write_scopes"])
    data["network"]["allow_hosts"] = sorted(data["network"]["allow_hosts"])
    data["approval"]["required_for"] = sorted(data["approval"]["required_for"])
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def _scope_inside(scope: str, parent: str) -> bool:
    base = parent.strip().strip("/")
    item = scope.strip().strip("/")
    return base == "." or item == base or item.startswith(f"{base}/")


def _intersect_scopes(left: list[str], right: list[str]) -> list[str]:
    if not left:
        return list(right)
    if not right:
        return list(left)
    return [item for item in left if any(_scope_inside(item, parent) for parent in right)]


def _intersect_allow(left: list[str], right: list[str]) -> list[str]:
    if not left:
        return list(right)
    if not right:
        return list(left)
    allowed = set(right)
    return [item for item in left if item in allowed]


def _min_optional(left: Any, right: Any) -> Any:
    values = [item for item in (left, right) if item is not None]
    return min(values) if values else None


def merge(parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    """父策略为上限，子策略只能收紧。"""

    result = copy.deepcopy(parent)
    result["tools"]["allow"] = _intersect_allow(
        child["tools"]["allow"], parent["tools"]["allow"]
    )
    result["tools"]["deny"] = sorted(
        set(child["tools"]["deny"]) | set(parent["tools"]["deny"])
    )
    result["mcp_servers"]["allow"] = _intersect_allow(
        child["mcp_servers"]["allow"], parent["mcp_servers"]["allow"]
    )
    result["mcp_servers"]["deny"] = sorted(
        set(child["mcp_servers"]["deny"]) | set(parent["mcp_servers"]["deny"])
    )
    for key in ("shell", "editor", "subagent"):
        result["execution"][key] = (
            bool(child["execution"][key]) and bool(parent["execution"][key])
        )
    result["read_only"] = bool(child["read_only"]) or bool(parent["read_only"])
    result["write_scopes"] = _intersect_scopes(
        child["write_scopes"], parent["write_scopes"]
    )
    parent_network = parent["network"]
    child_network = child["network"]
    mode = (
        child_network["mode"]
        if _NETWORK_ORDER[child_network["mode"]] >= _NETWORK_ORDER[parent_network["mode"]]
        else parent_network["mode"]
    )
    hosts = (
        _intersect_allow(child_network["allow_hosts"], parent_network["allow_hosts"])
        if mode == "whitelist"
        else []
    )
    result["network"] = {"mode": mode, "allow_hosts": sorted(set(hosts))}
    result["approval"]["required_for"] = sorted(
        set(child["approval"]["required_for"])
        | set(parent["approval"]["required_for"])
    )
    result["approval"]["timeout_s"] = _min_optional(
        child["approval"]["timeout_s"], parent["approval"]["timeout_s"]
    ) or 300
    for key in ("timeout_s", "max_turns", "max_tokens_budget"):
        result["limits"][key] = _min_optional(
            child["limits"][key], parent["limits"][key]
        )
    for key in ("recall", "capture"):
        result["memory"][key] = (
            bool(child["memory"][key]) and bool(parent["memory"][key])
        )
    return result


def _diff(parent: dict[str, Any], child: dict[str, Any]) -> list[str]:
    changes: list[str] = []
    if child["execution"] != parent["execution"]:
        for key in ("shell", "editor", "subagent"):
            if child["execution"][key] != parent["execution"][key]:
                changes.append(f"execution.{key}")
    if child["read_only"] != parent["read_only"]:
        changes.append("read_only")
    if sorted(child["tools"]["allow"]) != sorted(parent["tools"]["allow"]):
        changes.append("tools.allow")
    if sorted(child["tools"]["deny"]) != sorted(parent["tools"]["deny"]):
        changes.append("tools.deny")
    if (
        sorted(child["mcp_servers"]["allow"]) != sorted(parent["mcp_servers"]["allow"])
        or sorted(child["mcp_servers"]["deny"]) != sorted(parent["mcp_servers"]["deny"])
    ):
        changes.append("mcp_servers")
    if sorted(child["write_scopes"]) != sorted(parent["write_scopes"]):
        changes.append("write_scopes")
    if (
        child["network"]["mode"] != parent["network"]["mode"]
        or sorted(child["network"]["allow_hosts"]) != sorted(parent["network"]["allow_hosts"])
    ):
        changes.append("network")
    if sorted(child["approval"]["required_for"]) != sorted(
        parent["approval"]["required_for"]
    ):
        changes.append("approval.required_for")
    if child["approval"]["timeout_s"] != parent["approval"]["timeout_s"]:
        changes.append("approval.timeout_s")
    if child["limits"] != parent["limits"]:
        changes.append("limits")
    if child["memory"] != parent["memory"]:
        changes.append("memory")
    return changes


def baseline_policy() -> dict[str, Any]:
    raw = (settings.SECURITY_BASELINE_JSON or "{}").strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("SECURITY_BASELINE_JSON 不是合法 JSON，按默认基线执行")
        data = {}
    return normalize(data if isinstance(data, dict) else {})


def get_row(
    db: Session, tenant_id: int, scope: str, target_id: str = ""
) -> SecurityPolicy | None:
    return db.scalar(
        select(SecurityPolicy).where(
            SecurityPolicy.tenant_id == tenant_id,
            SecurityPolicy.scope == scope,
            SecurityPolicy.target_id == target_id,
        )
    )


def _row_settings(row: SecurityPolicy | None, base: dict[str, Any]) -> dict[str, Any]:
    if row is None:
        return copy.deepcopy(base)
    try:
        data = json.loads(row.settings_json or "{}")
    except json.JSONDecodeError:
        data = {}
    return normalize(data if isinstance(data, dict) else {}, base=base)


def effective_tenant(db: Session, tenant_id: int) -> dict[str, Any]:
    base = baseline_policy()
    row = get_row(db, tenant_id, SECURITY_SCOPE_TENANT)
    return merge(base, _row_settings(row, base))


def effective_agent(db: Session, tenant_id: int, slug: str) -> dict[str, Any]:
    parent = effective_tenant(db, tenant_id)
    row = get_row(db, tenant_id, SECURITY_SCOPE_AGENT, slug)
    return merge(parent, _row_settings(row, parent))


def effective_engine_agent(db: Session, tenant_id: int, agent_id: str) -> dict[str, Any]:
    parent = effective_tenant(db, tenant_id)
    row = get_row(db, tenant_id, SECURITY_SCOPE_ENGINE_AGENT, agent_id)
    return merge(parent, _row_settings(row, parent))


def save_policy(
    db: Session,
    *,
    tenant_id: int,
    actor_id: int,
    scope: str,
    target_id: str,
    payload: dict[str, Any],
) -> SecurityPolicy:
    if scope not in (
        SECURITY_SCOPE_TENANT,
        SECURITY_SCOPE_AGENT,
        SECURITY_SCOPE_ENGINE_AGENT,
    ):
        raise PolicyError("invalid_scope", "策略范围仅支持 tenant / agent / engine_agent")
    parent = (
        baseline_policy()
        if scope == SECURITY_SCOPE_TENANT
        else effective_tenant(db, tenant_id)
    )
    child = normalize(payload, base=parent)
    merged = merge(parent, child)
    if canonical(merged) != canonical(child):
        changes = _diff(parent, child)
        raise PolicyError(
            "cannot_loosen",
            f"只能在上一层基础上收紧，以下项尝试放宽：{'、'.join(changes) or '未知项'}",
        )
    row = get_row(db, tenant_id, scope, target_id)
    before = _row_settings(row, parent)
    after = child
    if row is None:
        row = SecurityPolicy(
            tenant_id=tenant_id,
            scope=scope,
            target_id=target_id,
            settings_json=json.dumps({
                key: after[key] for key in ("tools", "mcp_servers", "execution", "read_only",
                                            "write_scopes", "network", "approval", "limits",
                                            "memory")
            }, ensure_ascii=False),
            version=1,
            updated_by=actor_id,
        )
        db.add(row)
    else:
        row.settings_json = json.dumps({
            key: after[key] for key in ("tools", "mcp_servers", "execution", "read_only",
                                        "write_scopes", "network", "approval", "limits",
                                        "memory")
        }, ensure_ascii=False)
        row.version += 1
        row.updated_by = actor_id
    db.add(SecurityPolicyAudit(
        tenant_id=tenant_id,
        scope=scope,
        target_id=target_id,
        actor_id=actor_id,
        before_json=json.dumps(before, ensure_ascii=False),
        after_json=json.dumps(after, ensure_ascii=False),
        diff_json=json.dumps(_diff(before, after), ensure_ascii=False),
        version=row.version,
    ))
    db.commit()
    db.refresh(row)
    return row


def resolve_run_security(
    db: Session,
    tenant_id: int,
    agent_id: str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """返回随运行下发给引擎的有效策略；关闭总开关时返回空。"""

    if not settings.SECURITY_ENFORCE:
        return {}
    scope = SECURITY_SCOPE_ENGINE_AGENT if agent_id else SECURITY_SCOPE_TENANT
    target = agent_id or ""
    policy = (
        effective_engine_agent(db, tenant_id, agent_id)
        if agent_id
        else effective_tenant(db, tenant_id)
    )
    row = get_row(db, tenant_id, scope, target)
    version = row.version if row is not None else 1
    prefix = f"engine-{agent_id}" if agent_id else "tenant"
    if user_id:
        settings_row = db.scalar(
            select(UserCaptureSettings).where(UserCaptureSettings.user_id == user_id)
        )
        if settings_row is not None:
            policy["memory"]["recall"] = (
                bool(policy["memory"]["recall"])
                and bool(settings_row.memory_recall_enabled)
            )
            policy["memory"]["capture"] = (
                bool(policy["memory"]["capture"])
                and bool(settings_row.memory_capture_enabled)
            )
    return {**policy, "enabled": True, "policy_version": f"{prefix}-v{version}"}


def preview_policy(
    db: Session,
    tenant_id: int,
    scope: str,
    target_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if scope not in (
        SECURITY_SCOPE_TENANT,
        SECURITY_SCOPE_AGENT,
        SECURITY_SCOPE_ENGINE_AGENT,
    ):
        raise PolicyError("invalid_scope", "策略范围仅支持 tenant / agent / engine_agent")
    parent = (
        baseline_policy()
        if scope == SECURITY_SCOPE_TENANT
        else effective_tenant(db, tenant_id)
    )
    child = normalize(payload, base=parent)
    merged = merge(parent, child)
    loosened = canonical(merged) != canonical(child)
    return {
        "valid": not loosened,
        "loosened": loosened,
        "changes": _diff(parent, child),
        "effective": merged,
        "scope": scope,
        "target_id": target_id,
    }


def serialize(
    db: Session,
    tenant_id: int,
    agent_slug: Optional[str] = None,
    engine_agent_id: Optional[str] = None,
) -> dict[str, Any]:
    base = baseline_policy()
    tenant_row = get_row(db, tenant_id, SECURITY_SCOPE_TENANT)
    tenant = effective_tenant(db, tenant_id)
    payload: dict[str, Any] = {
        "baseline": base,
        "tenant": tenant,
        "tenant_version": tenant_row.version if tenant_row else 0,
        "enforce": bool(settings.SECURITY_ENFORCE),
    }
    if agent_slug:
        agent_row = get_row(db, tenant_id, SECURITY_SCOPE_AGENT, agent_slug)
        payload["agent"] = effective_agent(db, tenant_id, agent_slug)
        payload["agent_version"] = agent_row.version if agent_row else 0
        payload["agent_target"] = agent_slug
    if engine_agent_id:
        row = get_row(db, tenant_id, SECURITY_SCOPE_ENGINE_AGENT, engine_agent_id)
        payload["engine_agent"] = effective_engine_agent(db, tenant_id, engine_agent_id)
        payload["engine_agent_version"] = row.version if row else 0
        payload["engine_agent_target"] = engine_agent_id
    return payload


def list_audits(
    db: Session, tenant_id: int, limit: int = 50, offset: int = 0
) -> tuple[list[SecurityPolicyAudit], int]:
    stmt = select(SecurityPolicyAudit).where(
        SecurityPolicyAudit.tenant_id == tenant_id
    )
    rows = list(
        db.scalars(
            stmt.order_by(SecurityPolicyAudit.id.desc())
            .offset(offset)
            .limit(limit)
        ).all()
    )
    total = db.scalar(
        select(func.count()).select_from(SecurityPolicyAudit).where(
            SecurityPolicyAudit.tenant_id == tenant_id
        )
    )
    return rows, int(total or 0)