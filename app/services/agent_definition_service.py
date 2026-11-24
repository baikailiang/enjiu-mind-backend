"""AgentDefinition 注册表服务：种子、校验、CRUD 与公开投影。"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent_definition import (
    AGENT_STATUS_DISABLED,
    AGENT_STATUS_DRAFT,
    AGENT_STATUS_PUBLISHED,
    AgentDefinition,
)
from app.services.team_agent_catalog import TEAM_AGENTS

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHELL_TOOLS = {"pwsh", "bash", "shell", "terminal"}


class AgentDefinitionError(ValueError):
    pass


def _loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _clean_names(value: Any, limit: int = 32) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        name = str(item or "").strip()[:80]
        if name and name not in result:
            result.append(name)
        if len(result) >= limit:
            break
    return result


def _clean_scopes(value: Any, limit: int = 8) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        raw = str(item or "").strip()
        if not raw or raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw):
            continue
        scope = raw.replace("\\", "/").strip("/")
        if not scope or scope.startswith("../") or "/../" in scope or scope == "..":
            continue
        if scope not in result:
            result.append(scope)
        if len(result) >= limit:
            break
    return result


def _normalize_payload(data: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not partial or "slug" in data:
        slug = str(data.get("slug") or "").strip()
        if not _SLUG_RE.match(slug):
            raise AgentDefinitionError("slug 只能包含字母、数字、下划线、点和中划线")
        out["slug"] = slug
    for key, limit in (
        ("name", 80),
        ("role", 80),
        ("description", 2000),
        ("category", 32),
        ("system_prompt", 8000),
        ("reasoning_effort", 16),
    ):
        if not partial or key in data:
            out[key] = str(data.get(key) or "").strip()[:limit]
    if not partial or "tools" in data:
        out["tools"] = _clean_names(data.get("tools"))
    if not partial or "write_scopes" in data:
        out["write_scopes"] = _clean_scopes(data.get("write_scopes"))
    if not partial or "read_only" in data:
        out["read_only"] = bool(data.get("read_only"))
    if not partial or "output_contract" in data:
        contract = data.get("output_contract")
        out["output_contract"] = contract if isinstance(contract, dict) else {}
    if not partial or "model_id" in data:
        model_id = data.get("model_id")
        out["model_id"] = int(model_id) if model_id not in (None, "") else None
    if not partial or "max_tokens" in data:
        max_tokens = data.get("max_tokens")
        out["max_tokens"] = int(max_tokens) if max_tokens not in (None, "") else None
    if not partial or "team_enabled" in data:
        out["team_enabled"] = bool(data.get("team_enabled", True))
    if "status" in data:
        status = str(data.get("status") or "")
        if status not in (AGENT_STATUS_DRAFT, AGENT_STATUS_PUBLISHED, AGENT_STATUS_DISABLED):
            raise AgentDefinitionError("非法状态")
        out["status"] = status
    return out


def _apply(row: AgentDefinition, payload: dict[str, Any]) -> None:
    for key in (
        "slug", "name", "role", "description", "category", "system_prompt",
        "reasoning_effort", "read_only", "model_id", "max_tokens",
        "team_enabled", "status",
    ):
        if key in payload:
            setattr(row, key, payload[key])
    if "tools" in payload:
        row.tools_json = _dumps(payload["tools"])
    if "write_scopes" in payload:
        row.write_scopes_json = _dumps(payload["write_scopes"])
    if "output_contract" in payload:
        row.output_contract_json = _dumps(payload["output_contract"])


def _validate_publish(row: AgentDefinition) -> None:
    if not row.name.strip():
        raise AgentDefinitionError("发布前需要填写名称")
    if not row.system_prompt.strip():
        raise AgentDefinitionError("发布前需要填写 runtime prompt")
    tools = _loads(row.tools_json, [])
    if not tools:
        raise AgentDefinitionError("发布前至少配置一个工具")
    if row.read_only and _loads(row.write_scopes_json, []):
        raise AgentDefinitionError("只读 Agent 不能配置写入范围")


def ensure_seed(db: Session, tenant_id: int, user_id: int = 0) -> None:
    exists = db.scalar(
        select(AgentDefinition.id)
        .where(AgentDefinition.tenant_id == tenant_id)
        .limit(1)
    )
    if exists is not None:
        return
    for item in TEAM_AGENTS:
        row = AgentDefinition(
            tenant_id=tenant_id,
            slug=item["id"],
            name=item["name"],
            role=item["role"],
            description=item["description"],
            category=item.get("category", ""),
            system_prompt=item["persona"],
            tools_json=_dumps(item.get("tools") or []),
            write_scopes_json=_dumps(item.get("write_scopes") or []),
            read_only=not bool(item.get("write_scopes")),
            output_contract_json=_dumps(item.get("output_contract") or {}),
            team_enabled=True,
            status=AGENT_STATUS_PUBLISHED,
            version=1,
            created_by=user_id or None,
            updated_by=user_id or None,
        )
        db.add(row)
    db.commit()


def list_definitions(
    db: Session,
    tenant_id: int,
    *,
    published_only: bool = False,
    team_only: bool = False,
) -> list[dict[str, Any]]:
    stmt = select(AgentDefinition).where(AgentDefinition.tenant_id == tenant_id)
    if published_only:
        stmt = stmt.where(AgentDefinition.status == AGENT_STATUS_PUBLISHED)
    if team_only:
        stmt = stmt.where(AgentDefinition.team_enabled.is_(True))
    rows = db.scalars(stmt.order_by(AgentDefinition.id.asc())).all()
    return [to_public(row) for row in rows]


def get_row(
    db: Session, tenant_id: int, *, slug: str | None = None, agent_id: int | None = None
) -> AgentDefinition | None:
    stmt = select(AgentDefinition).where(AgentDefinition.tenant_id == tenant_id)
    if slug is not None:
        stmt = stmt.where(AgentDefinition.slug == slug)
    elif agent_id is not None:
        stmt = stmt.where(AgentDefinition.id == agent_id)
    else:
        return None
    return db.scalar(stmt)


def to_public(row: AgentDefinition, *, include_prompt: bool = False) -> dict[str, Any]:
    data = {
        "id": row.id,
        "slug": row.slug,
        "name": row.name,
        "role": row.role,
        "description": row.description,
        "category": row.category,
        "tools": _loads(row.tools_json, []),
        "write_scopes": _loads(row.write_scopes_json, []),
        "read_only": row.read_only,
        "output_contract": _loads(row.output_contract_json, {}),
        "model_id": row.model_id,
        "max_tokens": row.max_tokens,
        "reasoning_effort": row.reasoning_effort,
        "team_enabled": row.team_enabled,
        "status": row.status,
        "version": row.version,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if include_prompt:
        data["system_prompt"] = row.system_prompt
    return data


def create_definition(
    db: Session, tenant_id: int, user_id: int, data: dict[str, Any]
) -> AgentDefinition:
    payload = _normalize_payload(data)
    if get_row(db, tenant_id, slug=payload["slug"]) is not None:
        raise AgentDefinitionError("slug 已存在")
    row = AgentDefinition(
        tenant_id=tenant_id,
        tools_json="[]",
        write_scopes_json="[]",
        output_contract_json="{}",
        created_by=user_id,
        updated_by=user_id,
    )
    _apply(row, payload)
    row.status = AGENT_STATUS_DRAFT
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def update_definition(
    db: Session, row: AgentDefinition, user_id: int, data: dict[str, Any]
) -> AgentDefinition:
    payload = _normalize_payload(data, partial=True)
    if "slug" in payload and payload["slug"] != row.slug:
        if get_row(db, row.tenant_id, slug=payload["slug"]) is not None:
            raise AgentDefinitionError("slug 已存在")
    _apply(row, payload)
    row.version += 1
    row.updated_by = user_id
    db.commit()
    db.refresh(row)
    return row


def publish_definition(db: Session, row: AgentDefinition, user_id: int) -> AgentDefinition:
    _validate_publish(row)
    row.status = AGENT_STATUS_PUBLISHED
    row.updated_by = user_id
    db.commit()
    db.refresh(row)
    return row


def disable_definition(db: Session, row: AgentDefinition, user_id: int) -> AgentDefinition:
    row.status = AGENT_STATUS_DISABLED
    row.updated_by = user_id
    db.commit()
    db.refresh(row)
    return row


def delete_definition(db: Session, row: AgentDefinition) -> None:
    db.delete(row)
    db.commit()


def resolve_team_members(
    db: Session, tenant_id: int, ids: list[str]
) -> list[dict[str, Any]]:
    """Team 选择 → 已发布成员快照；保持传入顺序去重。"""
    selected: list[AgentDefinition] = []
    seen: set[str] = set()
    for raw in ids:
        slug = str(raw or "").strip()
        if not slug or slug in seen:
            continue
        row = get_row(db, tenant_id, slug=slug)
        if (
            row is None
            or row.status != AGENT_STATUS_PUBLISHED
            or not row.team_enabled
        ):
            raise AgentDefinitionError(f"不可加入团队的智能体：{slug}")
        seen.add(slug)
        selected.append(row)
    if not selected:
        raise AgentDefinitionError("至少选择一个团队智能体")
    return [
        {
            "id": row.slug,
            "name": row.name,
            "role": row.role,
            "description": row.description,
            "persona": row.system_prompt,
            "tools": _loads(row.tools_json, []),
            "write_scopes": _loads(row.write_scopes_json, []),
            "read_only": row.read_only,
            "output_contract": _loads(row.output_contract_json, {}),
            "model_id": row.model_id,
            "max_tokens": row.max_tokens,
            "version": row.version,
        }
        for row in selected
    ]
