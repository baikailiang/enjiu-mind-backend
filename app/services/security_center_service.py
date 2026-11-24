"""安全中心 P0：只读聚合（引擎健康、智能体风险、待审批、近期审计）。

P0 不引入策略表，也不改变执行行为；所有数字都来自现有引擎/任务/审计数据。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.agent_task import (
    TASK_STATUS_QUEUED,
    TASK_STATUS_RUNNING,
    AgentTask,
)
from app.services import agent_definition_service, agent_engine_registry
from app.services import agent_task_audit_service
from app.services.agent_engine_client import make_client
from app.services.agent_engine_registry import AgentEngineTarget
from app.services.permission_service import PermissionContext

_ACTIVE = (TASK_STATUS_QUEUED, TASK_STATUS_RUNNING)

_HIGH_TOOLS = {"bash", "pwsh", "shell", "terminal", "code_execute"}
_MCP_TOOLS = {"mcp_list", "mcp_call"}
_WEB_TOOLS = {"web_search", "web_fetch", "http_fetch"}
_FILE_TOOLS = {"str_replace_editor", "office_create"}


def is_admin(ctx: PermissionContext) -> bool:
    return bool(ctx.is_superuser) or ctx.tenant_role in ("owner", "admin")


def _risk(agent: dict[str, Any]) -> tuple[str, list[str], int]:
    tools = set(agent.get("tools") or [])
    scopes = [str(item) for item in (agent.get("write_scopes") or [])]
    reasons: list[str] = []
    high = False
    medium = False
    score = 20
    if tools & _HIGH_TOOLS:
        high = True
        score += 45
        reasons.append("可执行 Shell / 代码")
    if tools & _MCP_TOOLS:
        medium = True
        score += 10
        reasons.append("可调用 MCP 工具")
    if tools & _WEB_TOOLS:
        medium = True
        score += 15
        reasons.append("可访问外部网络")
    if tools & _FILE_TOOLS:
        medium = True
        score += 10
        reasons.append("可编辑或生成文件")
    if any(scope in (".", "/") for scope in scopes):
        high = True
        score += 30
        reasons.append("写入范围覆盖整个工作区")
    elif scopes:
        medium = True
        score += 15
        reasons.append("可写入工作区")
    if not reasons:
        reasons.append("仅检索 / 问答类工具")
    if agent.get("read_only"):
        reasons.append("标记为只读")
    level = "high" if high else "medium" if medium else "low"
    return level, reasons, max(0, min(100, score))


def list_agent_risks(db: Session, tenant_id: int) -> list[dict[str, Any]]:
    agents = agent_definition_service.list_definitions(
        db, tenant_id, published_only=True
    )
    result: list[dict[str, Any]] = []
    for agent in agents:
        level, reasons, score = _risk(agent)
        protected = bool(agent.get("tools")) or bool(agent.get("write_scopes")) \
            or bool(agent.get("read_only"))
        result.append({
            "id": agent["id"],
            "slug": agent["slug"],
            "name": agent["name"],
            "role": agent.get("role") or "",
            "tools": agent.get("tools") or [],
            "write_scopes": agent.get("write_scopes") or [],
            "read_only": bool(agent.get("read_only")),
            "team_enabled": bool(agent.get("team_enabled")),
            "model_id": agent.get("model_id"),
            "max_tokens": agent.get("max_tokens"),
            "status": agent.get("status"),
            "risk": level,
            "score": score,
            "reasons": reasons,
            "protected": protected,
        })
    order = {"high": 0, "medium": 1, "low": 2}
    result.sort(key=lambda item: (order.get(item["risk"], 9), item["slug"]))
    return result


def _team_target() -> AgentEngineTarget | None:
    url = str(settings.AGENT_TEAM_ENGINE_URL or "").strip().rstrip("/")
    if not url:
        return None
    return AgentEngineTarget(
        instance_id=None,
        base_url=url,
        token=str(settings.AGENT_TEAM_ENGINE_TOKEN or ""),
        agent_id=settings.AGENT_TEAM_AGENT_ID or "team-agent",
    )


async def _probe(label: str, target: AgentEngineTarget | None) -> dict[str, Any]:
    base = {
        "label": label,
        "base_url": target.base_url if target is not None else "",
        "ready": False,
        "runtime": "",
        "sandbox": None,
        "sandbox_backend": "",
        "sandbox_mode": "",
        "network": "",
        "maintenance": False,
        "runs_running": 0,
        "error": "",
    }
    if target is None:
        base["error"] = "未配置"
        return base
    try:
        async with make_client(target, timeout=3.0) as client:
            response = await client.get("/healthz")
        if response.status_code != 200:
            base["error"] = f"引擎返回 {response.status_code}"
            return base
        data = response.json()
        base.update({
            "ready": True,
            "runtime": str(data.get("runtime") or ""),
            "sandbox": data.get("sandbox"),
            "sandbox_backend": str(data.get("sandbox_backend") or ""),
            "sandbox_mode": str(data.get("sandbox_mode") or ""),
            "network": str(data.get("network") or ""),
            "maintenance": bool(data.get("maintenance")),
            "runs_running": int(data.get("runs_running") or 0),
        })
    except Exception as exc:  # noqa: BLE001 - 探活失败只展示，不影响页面
        base["error"] = f"不可达（{type(exc).__name__}）"
    return base


async def collect_engines(db: Session, tenant_id: int) -> list[dict[str, Any]]:
    document_target = agent_engine_registry.resolve_target(db, tenant_id, "document")
    task_target = agent_engine_registry.resolve_task_target(db, tenant_id)
    team_target = _team_target()
    return list(await asyncio.gather(
        _probe("文档引擎", document_target),
        _probe("任务引擎", task_target),
        _probe("团队引擎", team_target),
    ))


def _approval_stmt(ctx: PermissionContext):
    stmt = select(AgentTask).where(
        AgentTask.tenant_id == ctx.tenant_id,
        AgentTask.pending_input_json.isnot(None),
        AgentTask.status.in_(_ACTIVE),
    )
    if not is_admin(ctx):
        stmt = stmt.where(AgentTask.user_id == ctx.user_id)
    return stmt


def _serialize_pending(row: AgentTask, ctx: PermissionContext) -> dict[str, Any] | None:
    try:
        pending = json.loads(row.pending_input_json or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(pending, dict) or pending.get("kind") not in ("approval", "ask"):
        return None
    return {
        "task_id": row.id,
        "task_title": row.title or row.input_text[:80],
        "task_status": row.status,
        "user_id": row.user_id,
        "can_respond": row.user_id == ctx.user_id,
        "is_team": bool(row.team_json),
        "kind": pending.get("kind"),
        "title": pending.get("title") or "",
        "summary": pending.get("summary") or "",
        "action": pending.get("action") or "",
        "justification": pending.get("justification") or "",
        "risk": pending.get("risk") or "",
        "scope": pending.get("scope") or "",
        "command": pending.get("command") or "",
        "rollback": pending.get("rollback") or "",
        "timeout_s": pending.get("timeout_s"),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def list_approvals(
    db: Session, ctx: PermissionContext, limit: int = 50
) -> list[dict[str, Any]]:
    rows = db.scalars(
        _approval_stmt(ctx).order_by(AgentTask.updated_at.desc()).limit(limit)
    ).all()
    result = []
    for row in rows:
        item = _serialize_pending(row, ctx)
        if item is not None:
            result.append(item)
    return result


def count_approvals(db: Session, ctx: PermissionContext) -> int:
    stmt = _approval_stmt(ctx)
    count_stmt = select(func.count()).select_from(stmt.subquery())
    return int(db.scalar(count_stmt) or 0)


async def overview(db: Session, ctx: PermissionContext) -> dict[str, Any]:
    engines = await collect_engines(db, ctx.tenant_id)
    agents = list_agent_risks(db, ctx.tenant_id)
    total = len(agents)
    protected = sum(1 for item in agents if item["protected"])
    risk_counts = {
        "high": sum(1 for item in agents if item["risk"] == "high"),
        "medium": sum(1 for item in agents if item["risk"] == "medium"),
        "low": sum(1 for item in agents if item["risk"] == "low"),
    }
    rows, _ = agent_task_audit_service.list_audit_logs(
        db, tenant_id=ctx.tenant_id, limit=10, offset=0
    )
    recent = [agent_task_audit_service.serialize_audit(row) for row in rows]
    sandbox_active = any(
        engine["ready"] and (
            bool((engine.get("sandbox") or {}).get("enabled"))
            or engine.get("sandbox_backend") == "opensandbox"
            or engine.get("sandbox_mode") not in ("", "off")
        )
        for engine in engines
    )
    networks = sorted({engine["network"] for engine in engines if engine["network"]})
    return {
        "engines": engines,
        "agents": {
            "total": total,
            "protected": protected,
            "coverage": round(protected * 100 / total) if total else 0,
            "average_score": round(sum(item["score"] for item in agents) / total)
            if total else 0,
            **risk_counts,
        },
        "approvals": {"pending": count_approvals(db, ctx)},
        "sandbox": {
            "active": sandbox_active,
            "networks": networks,
            "network_blocked": bool(networks) and all(mode == "deny" for mode in networks),
        },
        "recent_events": recent,
        "notes": [
            "P1：运行级安全策略与强制审批门已生效；P2：沙箱网络白名单按运行下发。",
        ],
    }