"""平台级长期记忆：直连独立记忆服务（agent-engine-memory）。

任务引擎只负责执行；平台记忆的读写、抽取、槽位与冲突全部由记忆服务承担。
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import quote

from app.core.config import settings
from app.services.agent_engine_client import make_client
from app.services.agent_engine_registry import AgentEngineTarget

log = logging.getLogger(__name__)


class MemoryServiceError(RuntimeError):
    pass


def memory_user_key(tenant_id: Any, user_id: Any) -> str:
    return f"tenant:{tenant_id}:user:{user_id or 'anonymous'}"


def _namespace() -> str:
    return str(
        settings.MEMORY_ENGINE_NAMESPACE
        or settings.WORKFLOW_LONG_MEMORY_NAMESPACE
        or "enjiu-mind"
    )


def engine_target() -> AgentEngineTarget:
    """独立记忆服务目标；未配置时抛 MemoryServiceError（接口返回 503）。"""
    url = str(
        settings.MEMORY_ENGINE_URL
        or settings.WORKFLOW_LONG_MEMORY_ENGINE_URL
        or ""
    ).strip()
    if not url:
        raise MemoryServiceError("未配置独立记忆服务")
    token = str(
        settings.MEMORY_ENGINE_TOKEN
        or settings.WORKFLOW_LONG_MEMORY_ENGINE_TOKEN
        or ""
    ).strip()
    return AgentEngineTarget(instance_id=None, base_url=url.rstrip("/"),
                             token=token, agent_id="")


async def _rows(
    target: AgentEngineTarget, tenant_id: Any, user_id: Any, limit: int = 500
) -> list[dict[str, Any]]:
    params = {
        "user_id": memory_user_key(tenant_id, user_id),
        "agent_id": _namespace(),
        "limit": max(1, min(int(limit or 500), 500)),
    }
    try:
        async with make_client(target, timeout=10.0) as client:
            response = await client.get("/v1/memory/memories", params=params)
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("平台记忆读取失败：%s", exc)
        raise MemoryServiceError("长期记忆服务暂不可用") from exc
    rows = payload.get("memories") if isinstance(payload, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


async def list_memories(
    target: AgentEngineTarget,
    tenant_id: Any,
    user_id: Any,
    *,
    source_type: str = "",
    scope: str = "",
    type_: str = "",
    keyword: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    rows = await _rows(target, tenant_id, user_id, max(limit, 200))
    query = str(keyword or "").strip().lower()
    result: list[dict[str, Any]] = []
    for row in rows:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if source_type and str(metadata.get("source_type") or "") != source_type:
            continue
        if scope and str(metadata.get("scope") or "") != scope:
            continue
        if type_ and str(metadata.get("type") or "") != type_:
            continue
        content = str(row.get("memory") or "")
        if query and query not in content.lower():
            continue
        result.append(row)
    result.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return result[: max(1, min(int(limit or 200), 500))]


async def _find(
    target: AgentEngineTarget, tenant_id: Any, user_id: Any, memory_id: str
) -> dict[str, Any] | None:
    rows = await _rows(target, tenant_id, user_id)
    return next(
        (row for row in rows if str(row.get("id") or "") == str(memory_id)),
        None,
    )


async def update_memory(
    target: AgentEngineTarget,
    tenant_id: Any,
    user_id: Any,
    memory_id: str,
    content: str,
) -> bool:
    row = await _find(target, tenant_id, user_id, memory_id)
    if row is None:
        return False
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    user_key = memory_user_key(tenant_id, user_id)
    try:
        async with make_client(target, timeout=10.0) as client:
            if metadata.get("slot_key"):
                corrected = dict(metadata)
                corrected.update({
                    "source": "user_explicit",
                    "confidence": 1.0,
                    "stability": "stable",
                    "observed_at": time.time(),
                })
                response = await client.post(
                    "/v1/memory/upsert",
                    json={
                        "content": content,
                        "user_id": user_key,
                        "agent_id": _namespace(),
                        "metadata": corrected,
                    },
                )
                response.raise_for_status()
                return True
            deleted = await client.delete(
                f"/v1/memory/memories/{quote(memory_id, safe='')}"
            )
            if deleted.status_code not in (200, 204, 404):
                deleted.raise_for_status()
            response = await client.post(
                "/v1/memory/add",
                json={
                    "content": content,
                    "user_id": user_key,
                    "agent_id": _namespace(),
                    "metadata": metadata,
                },
            )
            response.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("平台记忆修改失败：%s", exc)
        return False


async def delete_memory(
    target: AgentEngineTarget,
    tenant_id: Any,
    user_id: Any,
    memory_id: str,
) -> bool:
    if not await _find(target, tenant_id, user_id, memory_id):
        return False
    try:
        async with make_client(target, timeout=10.0) as client:
            response = await client.delete(
                f"/v1/memory/memories/{quote(memory_id, safe='')}"
            )
            response.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("平台记忆删除失败：%s", exc)
        return False


async def resolve_memory(
    target: AgentEngineTarget,
    tenant_id: Any,
    user_id: Any,
    memory_id: str,
) -> bool:
    if not await _find(target, tenant_id, user_id, memory_id):
        return False
    try:
        async with make_client(target, timeout=10.0) as client:
            response = await client.post(
                f"/v1/memory/memories/{quote(memory_id, safe='')}/resolve",
                json={"action": "keep"},
            )
            response.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("平台记忆冲突处理失败：%s", exc)
        return False
