"""可选的检索重排。

配置来源按优先级：

1. 模型中心「重排序」下标记为默认且启用的记录，按知识库所属租户解析
   （本组织优先、平台级兜底）；
2. 环境变量 `RAG_RERANK_*`，作为旧部署的兜底。

阿里云百炼走**原生协议**：请求体 `{model, input: {query, documents},
parameters: {top_n}}`，响应取 `output.results`；其余地址保持通用的
`{model, query, documents, top_n}` / `results` 协议。

**契约：永不抛错。** 未配置、超时、非 2xx、响应结构不对、分数非法……一律返回
None，调用方沿用 RRF 融合顺序。重排只是锦上添花，不能因为它把 RAG 查询带挂。
"""
import logging
from dataclasses import dataclass
from typing import Optional, Sequence

import httpx

from app.core.config import settings
from app.services import endpoint_router
from app.services.dashscope_client import is_dashscope_base

log = logging.getLogger(__name__)

_DASHSCOPE_RERANK_PATH = "/services/rerank/text-rerank/text-rerank"


@dataclass(frozen=True)
class RerankConfig:
    """一次重排调用所需的完整配置。"""

    api_url: str
    api_key: str
    model: str
    timeout: float
    # dashscope：百炼原生 input/parameters；generic：通用 query/documents
    protocol: str
    # model_center / env，只用于日志，便于确认配置从哪来
    source: str


def _native_api_base(api_base: str) -> str:
    """把百炼的兼容端点换算成原生端点（实现统一在 endpoint_router）。"""
    return endpoint_router.dashscope_native_base(api_base)


def _config_from_parts(
    *,
    api_base: str,
    api_key: str,
    model: str,
    timeout: float,
    source: str,
) -> Optional[RerankConfig]:
    api_base = (api_base or "").strip()
    model = (model or "").strip()
    if not api_base or not model:
        return None
    if is_dashscope_base(api_base):
        if api_base.rstrip("/").endswith(_DASHSCOPE_RERANK_PATH):
            api_url = api_base.rstrip("/")
        else:
            api_url = _native_api_base(api_base) + _DASHSCOPE_RERANK_PATH
        protocol = "dashscope"
    else:
        api_url = api_base
        protocol = "generic"
    return RerankConfig(
        api_url=api_url,
        api_key=(api_key or "").strip(),
        model=model,
        timeout=max(1.0, float(timeout)),
        protocol=protocol,
        source=source,
    )


def _model_center_config(tenant_id: Optional[int]) -> Optional[RerankConfig]:
    """模型中心里当前租户的默认重排模型；没有可用记录返回 None。"""
    try:
        from app.db.session import SessionLocal
        from app.models.ai_model import MODEL_TYPE_RERANK
        from app.services import ai_model_service

        with SessionLocal() as db:
            record = ai_model_service.get_default_model(
                db, MODEL_TYPE_RERANK, tenant_id=tenant_id
            )
            if record is None:
                return None
            return _config_from_parts(
                api_base=record.api_base,
                api_key=record.api_key,
                model=record.model_name,
                timeout=settings.RAG_RERANK_TIMEOUT,
                source="model_center",
            )
    except Exception:  # noqa: BLE001 - 读配置失败只影响重排，不能影响检索
        log.warning("读取模型中心重排模型失败，回落环境变量", exc_info=True)
        return None


def _env_config() -> Optional[RerankConfig]:
    return _config_from_parts(
        api_base=settings.RAG_RERANK_API_URL,
        api_key=settings.RAG_RERANK_API_KEY,
        model=settings.RAG_RERANK_MODEL,
        timeout=settings.RAG_RERANK_TIMEOUT,
        source="env",
    )


def resolve_config(*, tenant_id: Optional[int] = None) -> Optional[RerankConfig]:
    """解析当前可用的重排配置：模型中心优先，环境变量兜底。

    `tenant_id` 为 None 时模型中心只认平台级记录（见 `get_default_model`），
    绝不随机取到某个组织登记的密钥。
    """
    if not settings.RAG_RERANK_ENABLED:
        return None
    config = _model_center_config(tenant_id)
    if config is not None:
        return config
    return _env_config()


def _payload(config: RerankConfig, query: str, documents: Sequence[str]) -> dict:
    docs = [str(document) for document in documents]
    if config.protocol == "dashscope":
        return {
            "model": config.model,
            "input": {"query": query, "documents": docs},
            # 让接口给全部候选打分；最终只取 top_k，但融合顺序需要完整的重排结果
            "parameters": {"top_n": len(docs)},
        }
    return {
        "model": config.model,
        "query": query,
        "documents": docs,
        "top_n": len(docs),
    }


def _result_items(data: object, config: RerankConfig) -> list:
    if config.protocol == "dashscope":
        output = data.get("output") if isinstance(data, dict) else None
        items = output.get("results") if isinstance(output, dict) else None
    else:
        items = data.get("results") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ValueError("rerank 响应缺少 results 列表")
    return items


def ranking(
    query: str,
    documents: Sequence[str],
    *,
    config: Optional[RerankConfig] = None,
    tenant_id: Optional[int] = None,
) -> Optional[list[int]]:
    """返回按相关性从高到低排列的候选下标；任何异常都返回 None。"""
    if not (query or "").strip() or not documents:
        return None
    if config is None:
        config = resolve_config(tenant_id=tenant_id)
    if config is None:
        return None

    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    payload = _payload(config, query, documents)

    try:
        with httpx.Client(
            timeout=config.timeout,
            trust_env=settings.LLM_TRUST_ENV,
        ) as client:
            response = client.post(
                config.api_url, headers=headers, json=payload
            )
            response.raise_for_status()
            data = response.json()

        items = _result_items(data, config)

        scored: list[tuple[int, float]] = []
        seen: set[int] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if not isinstance(index, int) or isinstance(index, bool):
                continue
            if index < 0 or index >= len(documents) or index in seen:
                continue
            raw_score = item.get("relevance_score", item.get("score"))
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if score != score:  # NaN
                continue
            seen.add(index)
            scored.append((index, score))

        if not scored:
            raise ValueError("rerank 响应没有可用的 index/relevance_score")
        scored.sort(key=lambda pair: (-pair[1], pair[0]))
        order = [index for index, _ in scored]
        log.info(
            "重排完成：来源=%s 模型=%s 候选=%d 顺序=%s",
            config.source,
            config.model,
            len(documents),
            order,
        )
        return order
    except Exception as exc:  # noqa: BLE001 - 本模块的契约就是永不抛错
        log.warning("重排调用失败，沿用融合检索顺序：%s", exc)
        return None
