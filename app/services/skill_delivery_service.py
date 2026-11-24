"""技能包交付：把租户启用中的技能包同步到任务引擎/Team 引擎。"""

from __future__ import annotations

import base64
import logging
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.skill_pack import SKILL_STATUS_ENABLED, SkillPack
from app.services import agent_engine_registry
from app.services.agent_engine_client import make_client
from app.services.agent_engine_registry import AgentEngineTarget
from app.services.skill_pack_service import load_pack_files

log = logging.getLogger(__name__)

_MAX_FILE_BYTES = 10 * 1024 * 1024


class SkillDeliveryError(Exception):
    pass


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


def _targets(db: Session, tenant_id: int) -> list[tuple[str, AgentEngineTarget]]:
    targets: list[tuple[str, AgentEngineTarget]] = []
    seen: set[tuple[str, str]] = set()
    for label, target in (
        ("task", agent_engine_registry.resolve_task_target(db, tenant_id)),
        ("team", _team_target()),
    ):
        if target is None:
            continue
        key = (target.base_url, target.token)
        if key in seen:
            continue
        seen.add(key)
        targets.append((label, target))
    return targets


def build_payload(db: Session, tenant_id: int) -> list[dict[str, Any]]:
    packs = db.scalars(
        select(SkillPack).where(
            SkillPack.status == SKILL_STATUS_ENABLED,
            or_(SkillPack.tenant_id == tenant_id, SkillPack.tenant_id.is_(None)),
        )
    ).all()
    payload: list[dict[str, Any]] = []
    for pack in packs:
        files = load_pack_files(db, pack)
        if not files:
            log.warning("技能包文件为空，跳过交付：%s", pack.name)
            continue
        items = []
        for path, data in files.items():
            if len(data) > _MAX_FILE_BYTES:
                raise SkillDeliveryError(f"技能包 {pack.name} 的文件超过 10MB：{path}")
            items.append({
                "path": path,
                "content_base64": base64.b64encode(data).decode("ascii"),
            })
        if not any(item["path"] == "SKILL.md" for item in items):
            raise SkillDeliveryError(f"技能包 {pack.name} 缺少 SKILL.md")
        payload.append({"name": pack.name, "files": items})
    return payload


async def _push(target: AgentEngineTarget, tenant_id: int, packs: list[dict[str, Any]]) -> dict:
    async with make_client(target, timeout=180.0) as client:
        response = await client.post(
            "/v1/admin/skills/replace",
            json={"tenant_id": str(tenant_id), "packs": packs},
        )
    if response.status_code != 200:
        raise SkillDeliveryError(
            f"引擎 {target.base_url} 同步失败：{response.status_code} "
            f"{response.text[:300]}"
        )
    return response.json()


async def sync_tenant(db: Session, tenant_id: int) -> dict[str, Any]:
    packs = build_payload(db, tenant_id)
    targets = _targets(db, tenant_id)
    if not targets:
        return {"tenant_id": tenant_id, "packs": len(packs), "results": [],
                "note": "未配置任务/Team 引擎"}
    results = []
    for label, target in targets:
        try:
            data = await _push(target, tenant_id, packs)
            results.append({"engine": label, "ok": True,
                            "packs": len(data.get("packs") or [])})
        except Exception as exc:  # noqa: BLE001 - 单引擎失败不影响其它引擎
            log.warning("技能交付失败：engine=%s tenant=%s %s", label, tenant_id, exc)
            results.append({"engine": label, "ok": False, "error": str(exc)[:300]})
    return {"tenant_id": tenant_id, "packs": len(packs), "results": results}


async def delivery_status(db: Session, tenant_id: int) -> dict[str, Any]:
    packs = db.scalars(
        select(SkillPack).where(
            SkillPack.status == SKILL_STATUS_ENABLED,
            or_(SkillPack.tenant_id == tenant_id, SkillPack.tenant_id.is_(None)),
        )
    ).all()
    enabled = sorted({pack.name for pack in packs})
    targets = _targets(db, tenant_id)
    results = []
    for label, target in targets:
        try:
            async with make_client(target, timeout=15.0) as client:
                response = await client.get(f"/v1/admin/skills/{tenant_id}")
            if response.status_code != 200:
                raise SkillDeliveryError(f"引擎返回 {response.status_code}")
            data = response.json()
            delivered = {str(item.get("name")) for item in (data.get("packs") or [])}
            results.append({
                "engine": label,
                "reachable": True,
                "delivered": sorted(delivered),
                "missing": sorted(set(enabled) - delivered),
                "extra": sorted(delivered - set(enabled)),
            })
        except Exception as exc:  # noqa: BLE001
            results.append({
                "engine": label,
                "reachable": False,
                "delivered": [],
                "missing": enabled,
                "extra": [],
                "error": str(exc)[:300],
            })
    return {"tenant_id": tenant_id, "enabled": enabled, "engines": results}