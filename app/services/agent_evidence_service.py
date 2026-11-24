"""智能体运行的证据登记。

工具网关每次返回证据时登记一条，分配稳定的 E 编号；智能体回答用
`[E12]` 引用。SSE 代理在运行结束后按登记顺序转成前端的 [1][2]。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

import redis

from app.core.config import settings

log = logging.getLogger(__name__)

_KEY_PREFIX = "enjiu:agent:evidence:"
_SEQ_PREFIX = "enjiu:agent:evidence:seq:"
_TTL_SECONDS = 3600


def _client() -> redis.Redis:
    return redis.Redis.from_url(settings.REDIS_URI, decode_responses=True)


def _safe_run_id(run_id: str) -> str:
    # run_id 只来自引擎头，做一次长度/字符收口，避免拼出异常 key
    return "".join(ch for ch in (run_id or "unknown") if ch.isalnum() or ch in "-_:")[:128] or "unknown"


def add_evidence(run_id: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """登记证据，返回带 evidence_id 的副本；Redis 不可用时返回原样（不影响工具）。"""
    if not entries:
        return []
    key_id = _safe_run_id(run_id)
    out: list[dict[str, Any]] = []
    try:
        client = _client()
        pipe = client.pipeline()
        for entry in entries:
            seq = client.incr(f"{_SEQ_PREFIX}{key_id}")
            item = dict(entry)
            item["evidence_id"] = f"E{seq}"
            item.setdefault("run_id", key_id)
            pipe.rpush(f"{_KEY_PREFIX}{key_id}", json.dumps(item, ensure_ascii=False, default=str))
            out.append(item)
        pipe.expire(f"{_KEY_PREFIX}{key_id}", _TTL_SECONDS)
        pipe.expire(f"{_SEQ_PREFIX}{key_id}", _TTL_SECONDS)
        pipe.execute()
        client.close()
        return out
    except Exception:  # noqa: BLE001 - 证据登记失败不能影响工具结果
        log.warning("证据登记失败：run_id=%s", run_id, exc_info=True)
        return entries


def list_evidence(run_id: str) -> list[dict[str, Any]]:
    key_id = _safe_run_id(run_id)
    try:
        client = _client()
        raw = client.lrange(f"{_KEY_PREFIX}{key_id}", 0, -1)
        client.close()
    except Exception:  # noqa: BLE001
        log.warning("证据读取失败：run_id=%s", run_id, exc_info=True)
        return []
    items: list[dict[str, Any]] = []
    for line in raw:
        try:
            item = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(item, dict):
            items.append(item)
    return items


def clear_evidence(run_id: str) -> None:
    key_id = _safe_run_id(run_id)
    try:
        client = _client()
        client.delete(f"{_KEY_PREFIX}{key_id}", f"{_SEQ_PREFIX}{key_id}")
        client.close()
    except Exception:  # noqa: BLE001
        log.warning("证据清理失败：run_id=%s", run_id, exc_info=True)
