"""Team 语义路由器：用模型判断任务是否需要多 Agent 协作并选择成员。

不使用关键词表。模型返回结构化 JSON；解析或校验失败时保守回退单 Agent。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Any

from sqlalchemy.orm import Session

from app.core.workflow_engine.executors.llm import LlmConfig, chat_completion
from app.services import agent_definition_service

log = logging.getLogger(__name__)

_SYSTEM = """你是任务路由器。判断一个任务是否需要多个专业角色协作完成。
只在任务确实包含可拆分、可并行的专业工作时才启用团队；简单问答、单文件修改、
单角色分析应使用单 Agent。需要团队时，从候选 Agent 中选择互补的成员，
不要为了凑人数选择无关角色。
只输出 JSON，不要输出 Markdown：
{"use_team": true/false, "members": ["agent-id"], "reason": "一句话理由", "confidence": 0.0-1.0}
"""

_CACHE_TTL_S = 600
_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


def build_llm_config(record: Any) -> LlmConfig | None:
    if record is None:
        return None
    api_base = str(getattr(record, "api_base", "") or "").strip()
    api_key = str(getattr(record, "api_key", "") or "").strip()
    model = str(getattr(record, "model_name", "") or "").strip()
    if not api_base or not api_key or not model:
        return None
    return LlmConfig(
        provider=str(getattr(record, "vendor", "") or "custom"),
        model=model,
        api_base=api_base,
        api_key=api_key,
    )


def _parse_json(text: str) -> dict[str, Any] | None:
    raw = text.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            return None
        try:
            value = json.loads(match.group(0))
        except (TypeError, ValueError):
            return None
    return value if isinstance(value, dict) else None


def _cache_key(text: str, candidates: list[dict[str, Any]]) -> str:
    payload = json.dumps(
        {
            "text": text,
            "agents": [
                (
                    item["slug"],
                    item["version"],
                    item["name"],
                    item["role"],
                    item["description"],
                )
                for item in candidates
            ],
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


async def decide_team(
    db: Session,
    tenant_id: int,
    text: str,
    llm: LlmConfig | None,
    *,
    timeout_s: float = 60.0,
) -> dict[str, Any] | None:
    """模型决定是否组队；无法得到可靠结果时返回 None（单 Agent）。"""
    candidates = agent_definition_service.list_definitions(
        db, tenant_id, published_only=True, team_only=True
    )
    if len(candidates) < 2 or llm is None:
        return None
    if len(_cache) > 512:
        _cache.clear()
    key = _cache_key(text, candidates)
    cached = _cache.get(key)
    if cached and time.monotonic() - cached[0] < _CACHE_TTL_S:
        return cached[1]

    catalog = [
        {
            "id": item["slug"],
            "name": item["name"],
            "role": item["role"],
            "description": item["description"],
            "tools": item.get("tools") or [],
            "write_scopes": item.get("write_scopes") or [],
        }
        for item in candidates
    ]
    messages = [
        {"role": "system", "content": _SYSTEM},
        {
            "role": "user",
            "content": (
                "任务：\n"
                f"{text}\n\n"
                "候选 Agent：\n"
                f"{json.dumps(catalog, ensure_ascii=False)}"
            ),
        },
    ]
    try:
        answer, _usage, _finish = await asyncio.wait_for(
            chat_completion(
                llm,
                messages,
                temperature=0.1,
                max_tokens=300,
                timeout=timeout_s,
            ),
            timeout=timeout_s + 1,
        )
    except Exception as exc:  # 路由失败不能阻塞任务创建
        log.warning("team semantic routing failed: %s", exc)
        _cache[key] = (time.monotonic(), None)
        return None

    parsed = _parse_json(answer)
    result: dict[str, Any] | None = None
    if parsed and bool(parsed.get("use_team")):
        valid_ids = {item["slug"] for item in candidates}
        members: list[str] = []
        for raw in parsed.get("members") or []:
            member = str(raw or "").strip()
            if member in valid_ids and member not in members:
                members.append(member)
        if len(members) >= 2:
            reason = str(parsed.get("reason") or "").strip()[:300]
            result = {
                "member_ids": members,
                "reason": reason or "模型判断该任务需要多角色协作",
                "confidence": parsed.get("confidence"),
            }
    _cache[key] = (time.monotonic(), result)
    return result
