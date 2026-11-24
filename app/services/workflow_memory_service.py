"""工作流长期记忆：调用 agent-engine 的 /v1/memory 接口（集中管理）。

只做薄客户端：确定 owner/任务范围、结构化抽取、分类、调用、超时降级、格式化注入。
存储、向量检索由 agent-engine + Mem0 完成；本项目不存记忆数据。

记忆按 metadata 分成「用户级」和「任务级」两类范围：
- 画像/偏好：scope=user，跨任务召回；
- 任务/约束/结论/知识/实体：scope=task，带 task_id，只召回当前任务。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import quote

import httpx

from app.core.config import settings

log = logging.getLogger(__name__)


class MemoryServiceError(RuntimeError):
    """agent-engine 不可用；管理接口据此返回 503，而不是 500。"""


_BACKGROUND_TASKS: set[asyncio.Task] = set()
_client: Optional[httpx.AsyncClient] = None

_MAX_RECALL_QUERY_CHARS = 2000
_MAX_CAPTURE_CHARS = 12000
_UNCERTAIN_CONFIDENCE = 0.6
#: 召回缓存上限；超过后清掉一半（按插入顺序，近似 FIFO）。
_RECALL_CACHE_MAX = 256

CATEGORY_LABELS = {
    "profile": "已知用户信息",
    "preference": "用户偏好",
    "task": "当前任务上下文",
    "constraint": "约束与要求",
    "conclusion": "已确认结论",
    "event": "相关历史",
    "knowledge": "已知知识",
    "knowledge_gap": "待补充知识",
    "entity": "相关实体",
    "other": "其他背景",
}
#: 注入顺序即优先级：硬约束和当前任务状态先给，画像/偏好靠后。
_CATEGORY_ORDER = (
    "constraint",
    "task",
    "conclusion",
    "knowledge_gap",
    "knowledge",
    "entity",
    "preference",
    "profile",
    "event",
    "other",
)
_USER_CATEGORIES = {"profile", "preference"}

#: 出现这些词时，除了语义检索，还要按时间拉取最近任务记忆（消解「上次/刚才」）。
_TIME_REFERENCE_HINTS = (
    "上次",
    "上一次",
    "刚才",
    "刚刚",
    "之前",
    "前面",
    "上一轮",
    "这轮",
    "本轮",
    "接着",
    "继续",
)
_ENTITY_BRACKETS = re.compile(r"[“\"「『《]([^”\"」』》]{2,24})[”\"」』》]")
_ENTITY_SUFFIX = re.compile(
    r"[\u4e00-\u9fa5A-Za-z0-9]{2,16}(?:专业|课程|岗位|项目|方案|部门|学院|学校|公司|平台|系统)"
)
_ENTITY_PREFIX = re.compile(
    r"^(?:请|帮我|帮忙|给我|我想|我要|需要|关于|针对|根据|"
    r"优化|修改|调整|生成|整理|分析|看看|看下|检查|处理|一下)+"
)
_ENTITY_STOPWORDS = {
    "这个方案",
    "那个方案",
    "该方案",
    "本方案",
    "新方案",
    "旧方案",
    "这份方案",
    "当前任务",
    "这个项目",
    "那个项目",
}


def _memory_engine_url() -> str:
    return str(
        settings.MEMORY_ENGINE_URL
        or settings.WORKFLOW_LONG_MEMORY_ENGINE_URL
        or settings.AGENT_ENGINE_URL
        or ""
    ).rstrip("/")


def _memory_namespace() -> str:
    return str(
        settings.MEMORY_ENGINE_NAMESPACE
        or settings.WORKFLOW_LONG_MEMORY_NAMESPACE
        or "enjiu-mind"
    )


def enabled() -> bool:
    return bool(_memory_engine_url())


def _user_key(tenant_id: Any, user_id: Any) -> str:
    """复合键：租户 + 用户，避免不同租户的同名用户共享记忆。"""
    return f"tenant:{tenant_id}:user:{user_id or 'anonymous'}"


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            base_url=_memory_engine_url(),
            timeout=httpx.Timeout(float(settings.WORKFLOW_LONG_MEMORY_TIMEOUT_S)),
            # agent-engine 是内网服务：默认不走系统代理，避免本地代理把请求拦成 502。
            trust_env=settings.AGENT_ENGINE_TRUST_ENV,
        )
    return _client


def _headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    token = str(
        settings.MEMORY_ENGINE_TOKEN
        or settings.WORKFLOW_LONG_MEMORY_ENGINE_TOKEN
        or settings.AGENT_ENGINE_TOKEN
        or ""
    ).strip()
    if token:
        headers["X-Engine-Token"] = token
    return headers


def _recall_timeout() -> httpx.Timeout:
    """召回在对话主链路上：读超时要短，连接超时更短。"""
    total = max(0.2, float(settings.WORKFLOW_LONG_MEMORY_RECALL_TIMEOUT_S or 2.0))
    return httpx.Timeout(total, connect=min(0.3, total))


def _write_timeout() -> httpx.Timeout:
    """写记忆在后台任务里：mem0 侧 embed 偶发慢，给足时间。"""
    total = max(1.0, float(settings.WORKFLOW_LONG_MEMORY_WRITE_TIMEOUT_S or 10.0))
    return httpx.Timeout(total, connect=min(1.0, total))


def _content_hash(text: str) -> str:
    """内容指纹：抽取顺序变化不会改变幂等键。"""
    normalized = re.sub(r"\s+", "", str(text or ""))
    return hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:16]


class _RecallBreaker:
    """进程内熔断：引擎连续不可用时直接跳过召回，避免每轮都等满超时。"""

    def __init__(self) -> None:
        self._failures = 0
        self._opened_at = 0.0

    def allow(self) -> bool:
        if self._opened_at <= 0:
            return True
        opened_for = time.monotonic() - self._opened_at
        if opened_for >= float(settings.WORKFLOW_LONG_MEMORY_BREAKER_OPEN_S or 0):
            # 半开：放一次请求探活，成功则清零，失败会重新打开。
            self._opened_at = 0.0
            self._failures = 0
            return True
        return False

    def success(self) -> None:
        self._failures = 0
        self._opened_at = 0.0

    def failure(self) -> None:
        self._failures += 1
        threshold = max(1, int(settings.WORKFLOW_LONG_MEMORY_BREAKER_FAILURES or 1))
        if self._failures >= threshold and self._opened_at <= 0:
            self._opened_at = time.monotonic()
            log.warning(
                "长期记忆召回熔断：连续 %s 次失败，暂停 %s 秒",
                self._failures,
                settings.WORKFLOW_LONG_MEMORY_BREAKER_OPEN_S,
            )

    def reset(self) -> None:
        self._failures = 0
        self._opened_at = 0.0


_recall_breaker = _RecallBreaker()
_RECALL_CACHE: dict[tuple[str, str, str], tuple[float, list[str]]] = {}


def _cache_get(user_key: str, task_id: str, query: str) -> Optional[list[str]]:
    ttl = float(settings.WORKFLOW_LONG_MEMORY_CACHE_TTL_S or 0)
    if ttl <= 0:
        return None
    key = (user_key, task_id, _content_hash(query))
    item = _RECALL_CACHE.get(key)
    if item is None:
        return None
    expires_at, lines = item
    if time.monotonic() >= expires_at:
        _RECALL_CACHE.pop(key, None)
        return None
    return list(lines)


def _cache_set(user_key: str, task_id: str, query: str, lines: list[str]) -> None:
    ttl = float(settings.WORKFLOW_LONG_MEMORY_CACHE_TTL_S or 0)
    if ttl <= 0 or not lines:
        return
    if len(_RECALL_CACHE) >= _RECALL_CACHE_MAX:
        for key in list(_RECALL_CACHE)[: _RECALL_CACHE_MAX // 2]:
            _RECALL_CACHE.pop(key, None)
    _RECALL_CACHE[(user_key, task_id, _content_hash(query))] = (
        time.monotonic() + ttl,
        list(lines),
    )


def _cache_invalidate(user_key: str) -> None:
    """写入成功后失效该用户的召回缓存，避免下一轮读到旧值。"""
    if not _RECALL_CACHE:
        return
    for key in [item for item in _RECALL_CACHE if item[0] == user_key]:
        _RECALL_CACHE.pop(key, None)


def query_from_inputs(inputs: dict[str, Any]) -> str:
    """用运行输入拼召回查询（只取字符串值，截断防超长）。"""
    parts: list[str] = []
    for value in (inputs or {}).values():
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    text = " ".join(parts)[:_MAX_RECALL_QUERY_CHARS]
    return text or ""


def _entities(text: str) -> list[str]:
    """轻量实体识别：引号/书名号里的名称，以及带领域后缀的名词。"""
    found: list[str] = _ENTITY_BRACKETS.findall(text)
    found.extend(_ENTITY_SUFFIX.findall(text))
    result: list[str] = []
    for raw in found:
        item = _ENTITY_PREFIX.sub("", str(raw or "").strip())
        if len(item) < 3 or item in _ENTITY_STOPWORDS:
            continue
        if item not in result:
            result.append(item)
        if len(result) >= 3:
            break
    return result


def _search_query(query: str) -> tuple[str, bool]:
    """扩写召回查询：时间指代补「最近进展」，实体名单独加权。"""
    text = str(query or "").strip()[:_MAX_RECALL_QUERY_CHARS]
    prefer_recent = any(hint in text for hint in _TIME_REFERENCE_HINTS)
    parts = [text]
    if prefer_recent:
        parts.append("最近的进展 已确认的结论 待办")
    entities = _entities(text)
    if entities:
        parts.append(" ".join(entities))
    return " ".join(part for part in parts if part), prefer_recent


def _confidence(hit: dict[str, Any]) -> float:
    metadata = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
    try:
        return float(metadata.get("confidence", 1.0))
    except (TypeError, ValueError):
        return 1.0


def _score(hit: dict[str, Any]) -> float:
    try:
        return float(hit.get("score") or 0)
    except (TypeError, ValueError):
        return 0.0


def is_uncertain(hit: dict[str, Any]) -> bool:
    """置信度介于 0 与阈值之间：注入时标「待确认」，管理页展示同一口径。"""
    return 0 < _confidence(hit) < _UNCERTAIN_CONFIDENCE


def _category_rank(hit: dict[str, Any]) -> int:
    metadata = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
    category = str(metadata.get("type") or "other")
    try:
        return _CATEGORY_ORDER.index(category)
    except ValueError:
        return len(_CATEGORY_ORDER) - 1


def _sort_hits(hits: list[dict[str, Any]], *, prefer_recent: bool) -> list[dict[str, Any]]:
    """约束/任务优先；普通查询按相关度，时间指代查询按时间倒序。"""
    recent = sorted(hits, key=lambda h: str(h.get("created_at") or ""), reverse=True)
    if prefer_recent:
        return sorted(recent, key=_category_rank)
    return sorted(recent, key=lambda h: (_category_rank(h), -_score(h)))


def classify_memory(text: str) -> str:
    """兼容旧调用方的纯规则分类；新链路由 agent-engine 负责分类。"""
    value = str(text or "")
    if any(word in value for word in ("不能", "不得", "禁止", "只允许", "务必", "必须")):
        return "constraint"
    if any(word in value for word in ("喜欢", "偏好", "希望", "不要", "格式", "字数", "简洁", "详细", "出处")):
        return "preference"
    if any(word in value for word in ("我是", "我在", "我的", "负责", "担任", "老师", "学生")):
        return "profile"
    if any(word in value for word in ("正在", "准备", "计划", "下一步", "待办", "继续", "上次", "这轮")):
        return "task"
    if any(word in value for word in ("结论", "决定", "确定采用", "就按", "最终选择")):
        return "conclusion"
    if any(word in value for word in ("不懂", "不明白", "不了解", "没学过", "第一次接触", "需要解释")):
        return "knowledge_gap"
    if any(word in value for word in ("专业", "课程", "岗位", "学校", "标准", "方案")):
        return "entity"
    if any(word in value for word in ("知道", "已经", "确认", "学会", "了解")):
        return "knowledge"
    return "other"


def _memory_lines(hits: list[dict[str, Any]]) -> list[str]:
    """按 metadata.type 分组，输出带类别标签的记忆行（保持传入顺序）。"""
    grouped: dict[str, list[str]] = {}
    seen: set[str] = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        text = str(hit.get("memory") or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        metadata = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
        category = str(metadata.get("type") or "other")
        label = CATEGORY_LABELS.get(category, CATEGORY_LABELS["other"])
        if is_uncertain(hit):
            text = f"{text}（待确认）"
        if metadata.get("conflict") is True:
            text = f"{text}（存在冲突）"
        grouped.setdefault(label, []).append(text)
    lines: list[str] = []
    for category in _CATEGORY_ORDER:
        label = CATEGORY_LABELS[category]
        for text in grouped.get(label, []):
            lines.append(f"[{label}] {text}")
    return lines


async def _search(
    query: str,
    user_id: str,
    top_k: int,
    metadata: dict[str, Any],
    *,
    timeout: Optional[httpx.Timeout] = None,
) -> list[dict[str, Any]]:
    body = {
        "query": query,
        "user_id": user_id,
        "agent_id": _memory_namespace(),
        "top_k": top_k,
        "metadata": metadata,
    }
    kwargs: dict[str, Any] = {"json": body, "headers": _headers()}
    if timeout is not None:
        kwargs["timeout"] = timeout
    response = await _get_client().post("/v1/memory/search", **kwargs)
    response.raise_for_status()
    payload = response.json()
    hits = payload.get("results") if isinstance(payload, dict) else None
    return [item for item in hits if isinstance(item, dict)] if isinstance(hits, list) else []


async def _list_recent(
    user_id: str,
    task_id: str,
    limit: int,
    *,
    timeout: Optional[httpx.Timeout] = None,
) -> list[dict[str, Any]]:
    """按时间倒序列出最近记忆；只保留用户级和当前任务级。"""
    params = {
        "user_id": user_id,
        "agent_id": _memory_namespace(),
        "limit": limit,
    }
    kwargs: dict[str, Any] = {"params": params, "headers": _headers()}
    if timeout is not None:
        kwargs["timeout"] = timeout
    response = await _get_client().get("/v1/memory/memories", **kwargs)
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("memories") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if str(metadata.get("scope") or "") == "user":
            result.append({**row, "_recent": True})
        elif task_id and str(metadata.get("task_id") or "") == task_id:
            result.append({**row, "_recent": True})
    return result


async def _management_rows(tenant_id: Any, user_id: Any, task_id: str, limit: int) -> list[dict[str, Any]]:
    try:
        return await _list_recent(_user_key(tenant_id, user_id), task_id, limit)
    except Exception as exc:  # noqa: BLE001 - 统一转成 503，避免管理接口报 500
        log.warning("长期记忆列表读取失败：%s", exc)
        raise MemoryServiceError("长期记忆服务暂不可用") from exc


async def list_memories(
    tenant_id: Any,
    user_id: Any,
    *,
    task_id: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """管理页用：列出该用户在本任务下的全部记忆（按时间倒序）。"""
    if not enabled():
        return []
    rows = await _management_rows(
        tenant_id,
        user_id,
        task_id,
        max(1, min(int(limit or 100), 200)),
    )
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return [{key: value for key, value in row.items() if key != "_recent"} for row in rows]


async def _all_rows(tenant_id: Any, user_id: Any, limit: int = 500) -> list[dict[str, Any]]:
    """平台记忆：读取当前用户在同一记忆命名空间下的全部 user/task 记忆。"""
    params = {
        "user_id": _user_key(tenant_id, user_id),
        "agent_id": _memory_namespace(),
        "limit": max(1, min(int(limit or 500), 500)),
    }
    response = await _get_client().get(
        "/v1/memory/memories", params=params, headers=_headers()
    )
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("memories") if isinstance(payload, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


async def list_platform_memories(
    tenant_id: Any,
    user_id: Any,
    *,
    source_type: str = "",
    scope: str = "",
    type_: str = "",
    keyword: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    """设置页「记忆中心」：当前用户跨应用、跨任务的平台记忆。"""
    if not enabled():
        return []
    try:
        rows = await _all_rows(tenant_id, user_id, max(limit, 200))
    except Exception as exc:  # noqa: BLE001 - 统一转成 503
        log.warning("平台记忆列表读取失败：%s", exc)
        raise MemoryServiceError("长期记忆服务暂不可用") from exc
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


async def update_platform_memory(
    tenant_id: Any, user_id: Any, memory_id: Any, *, content: str
) -> bool:
    rows = await _all_rows(tenant_id, user_id)
    target = next(
        (row for row in rows if str(row.get("id") or "") == str(memory_id)),
        None,
    )
    if target is None:
        return False
    metadata = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
    return await update_memory(
        tenant_id,
        user_id,
        memory_id,
        content=content,
        task_id=str(metadata.get("task_id") or ""),
    )


async def delete_platform_memory(
    tenant_id: Any, user_id: Any, memory_id: Any
) -> bool:
    rows = await _all_rows(tenant_id, user_id)
    target = next(
        (row for row in rows if str(row.get("id") or "") == str(memory_id)),
        None,
    )
    if target is None:
        return False
    metadata = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
    return await delete_memory(
        tenant_id,
        user_id,
        memory_id,
        task_id=str(metadata.get("task_id") or ""),
    )


async def resolve_platform_memory(
    tenant_id: Any, user_id: Any, memory_id: Any
) -> bool:
    rows = await _all_rows(tenant_id, user_id)
    target = next(
        (row for row in rows if str(row.get("id") or "") == str(memory_id)),
        None,
    )
    if target is None:
        return False
    metadata = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
    return await resolve_conflict(
        tenant_id,
        user_id,
        memory_id,
        task_id=str(metadata.get("task_id") or ""),
    )


async def _capture_turn(
    tenant_id: Any,
    user_id: Any,
    *,
    user_text: str,
    assistant_text: str,
    task_id: str,
    app_id: Any = None,
    workflow_id: Any = None,
    run_id: Any = None,
    channel: Any = None,
) -> bool:
    """把一轮问答交给 agent-engine 的通用记忆内核（抽取/分类/槽位/冲突）。"""
    body: dict[str, Any] = {
        "user_id": _user_key(tenant_id, user_id),
        "agent_id": _memory_namespace(),
        "user_text": str(user_text or "")[:_MAX_CAPTURE_CHARS],
        "assistant_text": str(assistant_text or "")[:_MAX_CAPTURE_CHARS],
        "task_id": str(task_id or ""),
        "metadata": {
            "source_type": "workflow",
            "source_id": f"workflow:{workflow_id or app_id or ''}",
            "app_id": app_id,
            "workflow_id": workflow_id,
        },
        "evidence": {
            "run_id": run_id,
            "app_id": app_id,
            "workflow_id": workflow_id,
            "channel": channel,
        },
    }
    if run_id:
        body["idempotency_key"] = f"run:{run_id}"
    try:
        response = await _get_client().post(
            "/v1/memory/capture", json=body, headers=_headers(),
            timeout=_write_timeout(),
        )
        if response.status_code == 404:
            log.warning("agent-engine 未提供 /v1/memory/capture，跳过长期记忆沉淀")
            return False
        response.raise_for_status()
        payload = response.json() if response.content else {}
        payload = payload if isinstance(payload, dict) else {}
        if payload.get("ok") is False:
            log.error("长期记忆写入未生效：run=%s payload=%s", run_id or "-", payload)
            return False
        if payload.get("skipped"):
            reason = str(payload.get("reason") or "")
            if reason == "extractor_unavailable":
                log.warning("长期记忆抽取模型未配置，本轮跳过沉淀：run=%s", run_id or "-")
            return True
        _cache_invalidate(_user_key(tenant_id, user_id))
        return True
    except Exception as exc:  # noqa: BLE001 - 沉淀失败不能影响会话回写
        log.warning("长期记忆提交失败：%s", exc)
        return False


async def _recall_context(
    tenant_id: Any,
    user_id: Any,
    query: str,
    *,
    task_id: str = "",
) -> str:
    """调用 agent-engine 的通用召回内核；失败由 recall 统一熔断处理。"""
    body = {
        "user_id": _user_key(tenant_id, user_id),
        "agent_id": _memory_namespace(),
        "query": str(query or "").strip()[:_MAX_RECALL_QUERY_CHARS],
        "task_id": str(task_id or ""),
        "scopes": ["user", "task"],
        "top_k": max(1, int(settings.WORKFLOW_LONG_MEMORY_TOP_K or 5)),
        "min_score": float(settings.WORKFLOW_LONG_MEMORY_MIN_SCORE or 0),
        "min_confidence": float(settings.WORKFLOW_LONG_MEMORY_MIN_CONFIDENCE or 0),
    }
    response = await _get_client().post(
        "/v1/memory/recall", json=body, headers=_headers(), timeout=_recall_timeout()
    )
    if response.status_code == 404:
        log.warning("agent-engine 未提供 /v1/memory/recall，跳过长期记忆召回")
        return ""
    response.raise_for_status()
    payload = response.json() if response.content else {}
    return str(payload.get("context") or "") if isinstance(payload, dict) else ""


async def recall(
    tenant_id: Any,
    user_id: Any,
    query: str,
    *,
    task_id: str = "",
) -> list[str]:
    """召回长期记忆：查询理解、检索、排序与上下文块全部由 agent-engine 完成。"""
    if not enabled() or not query.strip():
        return []
    user_key = _user_key(tenant_id, user_id)
    cached = _cache_get(user_key, task_id, query)
    if cached is not None:
        return cached
    if not _recall_breaker.allow():
        # 熔断期间直接跳过：本轮记忆为空，但不给对话增加任何延迟。
        log.debug("长期记忆召回已熔断，本轮跳过")
        return []
    try:
        context = await _recall_context(tenant_id, user_id, query, task_id=task_id)
    except Exception as exc:  # noqa: BLE001 - 记忆失败只是少了上下文
        _recall_breaker.failure()
        log.warning("长期记忆召回失败：%s", exc)
        return []
    _recall_breaker.success()
    lines = [context] if context else []
    _cache_set(user_key, task_id, query, lines)
    return lines


async def _add(content: str, user_key: str, metadata: dict[str, Any]) -> bool:
    body: dict[str, Any] = {
        "content": str(content or "").strip()[:_MAX_CAPTURE_CHARS],
        "user_id": user_key,
        "agent_id": _memory_namespace(),
        "metadata": metadata,
    }
    if not body["content"]:
        return False
    try:
        response = await _get_client().post(
            "/v1/memory/add", json=body, headers=_headers(), timeout=_write_timeout()
        )
        response.raise_for_status()
        _cache_invalidate(user_key)
        return True
    except Exception as exc:  # noqa: BLE001 - 沉淀失败不能影响会话回写
        log.warning("长期记忆沉淀失败：%s", exc)
        return False


async def _upsert(
    content: str,
    user_key: str,
    metadata: dict[str, Any],
    *,
    idempotency_key: str = "",
) -> bool:
    """提交候选记忆给 agent-engine 做槽位冲突判定；返回是否真的生效。

    旧版 agent-engine 没有 /upsert 时回落 /add（纯追加，无生命周期）。
    200 不代表生效：引擎用 action=FAILED 表示后端没写进去，必须显式判掉。
    """
    body: dict[str, Any] = {
        "content": str(content or "").strip()[:_MAX_CAPTURE_CHARS],
        "user_id": user_key,
        "agent_id": _memory_namespace(),
        "metadata": metadata,
    }
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    if not body["content"]:
        return False
    try:
        response = await _get_client().post(
            "/v1/memory/upsert", json=body, headers=_headers(), timeout=_write_timeout()
        )
        if response.status_code == 404:
            # 旧引擎没有 upsert：保持纯追加兼容。
            return await _add(content, user_key, metadata)
        response.raise_for_status()
        payload = response.json() if response.content else {}
        payload = payload if isinstance(payload, dict) else {}
        action = str(payload.get("action") or "").upper()
        if payload.get("ok") is False or action in ("FAILED", "REJECTED"):
            log.warning(
                "长期记忆未生效：action=%s error=%s slot=%s run=%s",
                action or "-",
                payload.get("error") or "-",
                payload.get("slot_key") or "-",
                metadata.get("run_id") or "-",
            )
            return False
        _cache_invalidate(user_key)
        return True
    except httpx.HTTPStatusError as exc:
        # 503/422 的 body 里带着 action/slot/error，日志里保留，便于定位。
        detail = ""
        try:
            payload = exc.response.json()
            if isinstance(payload, dict):
                detail = (
                    f" action={payload.get('action') or '-'}"
                    f" error={payload.get('error') or '-'}"
                    f" slot={payload.get('slot_key') or '-'}"
                    f" run={metadata.get('run_id') or '-'}"
                )
        except Exception:  # noqa: BLE001 - body 不是 JSON 时只记状态码
            pass
        log.warning("长期记忆提交失败：%s%s", exc, detail)
        return False
    except Exception as exc:  # noqa: BLE001 - 沉淀失败不能影响会话回写
        log.warning("长期记忆提交失败：%s", exc)
        return False


async def _delete_raw(memory_id: Any) -> bool:
    try:
        response = await _get_client().delete(
            f"/v1/memory/memories/{quote(str(memory_id), safe='')}",
            headers=_headers(),
        )
        response.raise_for_status()
        return True
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return False
        log.warning("长期记忆删除失败：%s", exc)
        return False
    except Exception as exc:  # noqa: BLE001 - 管理操作失败只影响本次请求
        log.warning("长期记忆删除失败：%s", exc)
        return False


async def delete_memory(
    tenant_id: Any,
    user_id: Any,
    memory_id: Any,
    *,
    task_id: str = "",
) -> bool:
    """删除一条属于当前用户的记忆；先校验归属，避免任意 id 被删除。"""
    if not enabled() or not str(memory_id or "").strip():
        return False
    rows = await _management_rows(tenant_id, user_id, task_id, 200)
    if not any(str(row.get("id") or "") == str(memory_id) for row in rows):
        return False
    deleted = await _delete_raw(memory_id)
    if deleted:
        _cache_invalidate(_user_key(tenant_id, user_id))
    return deleted


async def update_memory(
    tenant_id: Any,
    user_id: Any,
    memory_id: Any,
    *,
    content: str,
    task_id: str = "",
) -> bool:
    """修改一条记忆：有槽位的走 upsert（用户显式纠正，旧值被版本化替换）。

    旧引擎/旧记忆没有槽位时保持删旧写新，写新失败时把原内容补回去。
    """
    if not enabled() or not str(content or "").strip():
        return False
    user_key = _user_key(tenant_id, user_id)
    rows = await _management_rows(tenant_id, user_id, task_id, 200)
    target = next(
        (row for row in rows if str(row.get("id") or "") == str(memory_id)),
        None,
    )
    if target is None:
        return False
    original = str(target.get("memory") or "").strip()
    metadata = target.get("metadata") if isinstance(target.get("metadata"), dict) else {}
    if metadata.get("slot_key"):
        # 用户显式纠正:来源优先级最高,同一槽位会被新版本替换。
        corrected = dict(metadata)
        corrected.update({
            "source": "user_explicit",
            "confidence": 1.0,
            "stability": "stable",
            "observed_at": time.time(),
        })
        return await _upsert(
            content,
            user_key,
            corrected,
            idempotency_key=f"manage:{memory_id}",
        )
    if not await _delete_raw(memory_id):
        return False
    if await _add(content, user_key, dict(metadata)):
        return True
    if original:
        # 新内容没写进去时恢复旧记忆，避免用户改一次反而丢数据。
        await _add(original, user_key, dict(metadata))
    return False


async def resolve_conflict(
    tenant_id: Any,
    user_id: Any,
    memory_id: Any,
    *,
    task_id: str = "",
) -> bool:
    """采用冲突组里的这一条记忆，其余同槽位记忆由 agent-engine 降级。"""
    if not enabled() or not str(memory_id or "").strip():
        return False
    rows = await _management_rows(tenant_id, user_id, task_id, 200)
    if not any(str(row.get("id") or "") == str(memory_id) for row in rows):
        return False
    try:
        response = await _get_client().post(
            f"/v1/memory/memories/{quote(str(memory_id), safe='')}/resolve",
            json={"action": "keep"},
            headers=_headers(),
        )
        response.raise_for_status()
        _cache_invalidate(_user_key(tenant_id, user_id))
        return True
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return False
        log.warning("长期记忆冲突处理失败：%s", exc)
        return False
    except Exception as exc:  # noqa: BLE001 - 管理操作失败只影响本次请求
        log.warning("长期记忆冲突处理失败：%s", exc)
        return False


async def capture(
    tenant_id: Any,
    user_id: Any,
    content: str,
    *,
    metadata: dict[str, Any] | None = None,
) -> None:
    """把一段文本原样沉淀为长期记忆；失败只记日志。"""
    if not enabled() or not str(content or "").strip():
        return
    await _add(content, _user_key(tenant_id, user_id), metadata or {})


async def remember_turn(
    tenant_id: Any,
    user_id: Any,
    *,
    user_text: str,
    assistant_text: str,
    task_id: str,
    app_id: Any = None,
    workflow_id: Any = None,
    run_id: Any = None,
    channel: Any = None,
) -> None:
    """把一轮问答交给 agent-engine：抽取、分类、槽位与冲突都由引擎完成。"""
    if not enabled():
        return
    await _capture_turn(
        tenant_id,
        user_id,
        user_text=user_text,
        assistant_text=assistant_text,
        task_id=task_id,
        app_id=app_id,
        workflow_id=workflow_id,
        run_id=run_id,
        channel=channel,
    )


def _on_done(task: asyncio.Task) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("长期记忆后台任务异常：%s", exc)


def schedule_turn_capture(
    tenant_id: Any,
    user_id: Any,
    *,
    user_text: str,
    assistant_text: str,
    task_id: str,
    app_id: Any = None,
    workflow_id: Any = None,
    run_id: Any = None,
    channel: Any = None,
) -> None:
    """在已有事件循环里异步沉淀一轮问答；没有循环（同步测试等）则跳过。"""
    if not enabled() or not (str(user_text or "").strip() or str(assistant_text or "").strip()):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(
        remember_turn(
            tenant_id,
            user_id,
            user_text=user_text,
            assistant_text=assistant_text,
            task_id=task_id,
            app_id=app_id,
            workflow_id=workflow_id,
            run_id=run_id,
            channel=channel,
        )
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_on_done)


async def close_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None
