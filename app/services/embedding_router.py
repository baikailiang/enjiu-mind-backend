"""
向量化调用路由：按模型来源把文本分给对应厂商的调用链路。

知识库（或模型中心默认）解析出的 EmbeddingConfig 里带着厂商地址，据此分流：

- 智谱（open.bigmodel.cn）：走 zhipu_embedding_client；
- 阿里云百炼（aliyuncs.com）：走 dashscope_embedding_client（DashScope SDK）；
- 火山引擎 (ark.cn-beijing.volces.com)：走 volces_embedding_client（Ark SDK，
  doubao-embedding-vision 多模态向量）；
- 百度千帆 (qianfan.baidubce.com）：走 baidu_embedding_client；
- 其余（本地部署、别家厂商）：走 embedding_client 的通用 OpenAI 兼容接口。

各家之所以要单独接，是把「模型中心的登记值」真正作用到调用上，否则会拿到
与登记维度不一致的向量：

- 智谱 embedding-3 用 dimensions 对齐 256/512/1024/2048；
- 阿里云 qwen3.7 / v4 / v3 用 dimension 对齐自定义档位；
- 火山 doubao-embedding-vision 只走 Ark 的 multimodal_embeddings，不走通用
  OpenAI /embeddings（视觉向量模型没有标准文本端点）；
- 百度千帆 v2 本身是 OpenAI 兼容端，但带「单批 16 条上限」的厂商限制，单独走。

入库（document_indexer 等各索引器）与检索（Haystack 的查询向量组件）都必须
走这同一条路由：查询向量和库里的向量必须出自同一个模型、同一个向量空间，
否则检索结果没有意义。config 必传、没有环境变量兜底 —— 拿不到配置就说明
上游没解析到模型，直接报错（见 `active_api_base`）。

在这一层统一做三件事（所有厂商共用）：

1. **进程内 LRU 缓存**：同一个模型下相同文本只算一次。重复导入、语义切分与
   正式入库遇到同一段文字时，直接命中缓存，少发请求、少花钱。
2. **有限重试**：网络抖动、5xx、429 自动退避重试；401/403 这类确定性错误不重试。
3. **批量过大自适应**：服务端返回 422/413（典型是本地 TEI 只收 4 条）时，
   自动把批次对半拆开重发，不需要人工改 EMBEDDING_BATCH_SIZE。
"""
import hashlib
import logging
import time
from collections import OrderedDict
from threading import Lock
from typing import Optional
from urllib.parse import urlparse

from app.core.config import settings
from app.services import (
    baidu_embedding_client,
    dashscope_embedding_client,
    embedding_client,
    volces_embedding_client,
    zhipu_embedding_client,
)
from app.services.embedding_client import EmbeddingConfig

log = logging.getLogger(__name__)

# 进程内缓存：key = (address, model, dimension, text_sha256) -> vector
_CACHE: "OrderedDict[tuple[str, str, int, str], list[float]]" = OrderedDict()
_CACHE_LOCK = Lock()


def active_api_base(config: EmbeddingConfig) -> str:
    """实际生效的接口地址：只认调用方解析出的模型配置。"""
    return config.api_base.strip()


def _route(texts: list[str], config: EmbeddingConfig) -> list[list[float]]:
    """按模型来源调用对应厂商链路。"""
    api_base = active_api_base(config)
    if zhipu_embedding_client.is_zhipu_base(api_base):
        return zhipu_embedding_client.embed_texts(texts, config)
    if dashscope_embedding_client.is_dashscope_base(api_base):
        return dashscope_embedding_client.embed_texts(texts, config)
    if volces_embedding_client.is_volces_base(api_base):
        return volces_embedding_client.embed_texts(texts, config)
    if baidu_embedding_client.is_baidu_base(api_base):
        return baidu_embedding_client.embed_texts(texts, config)
    return embedding_client.embed_texts(texts, config)


def _is_batch_limit_error(exc: Exception) -> bool:
    message = str(exc)
    return "422" in message or "413" in message or "batch" in message.lower()


def _is_auth_error(exc: Exception) -> bool:
    message = str(exc)
    return " 401" in message or " 403" in message or "Unauthorized" in message


def _call_with_recovery(
    texts: list[str], config: EmbeddingConfig, *, depth: int = 0
) -> list[list[float]]:
    """调用厂商链路；批量过大时对半拆分，瞬时错误退避重试。"""
    max_retries = max(0, int(settings.EMBEDDING_MAX_RETRIES or 0))
    backoff = max(0.0, float(settings.EMBEDDING_RETRY_BACKOFF_SECONDS or 0))
    last_error: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            return _route(texts, config)
        except Exception as exc:  # noqa: BLE001 - 需要按错误类型决定拆批/重试
            last_error = exc
            # 批量上限：对半拆开重发，直到单条也能过（或确实不是批量问题）
            if len(texts) > 1 and _is_batch_limit_error(exc):
                middle = len(texts) // 2
                log.info(
                    "向量批量过大，自动拆分为 %d + %d 条后重试：%s",
                    middle,
                    len(texts) - middle,
                    exc,
                )
                left = _call_with_recovery(texts[:middle], config, depth=depth + 1)
                right = _call_with_recovery(texts[middle:], config, depth=depth + 1)
                return [*left, *right]
            if _is_auth_error(exc) or attempt >= max_retries:
                raise
            wait = backoff * (attempt + 1)
            log.warning(
                "向量化调用失败，第 %d 次重试（等待 %.1fs）：%s",
                attempt + 1,
                wait,
                exc,
            )
            if wait > 0:
                time.sleep(wait)
    raise last_error or RuntimeError("向量化调用失败")


def _cache_key(text: str, config: EmbeddingConfig) -> tuple[str, str, int, str]:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return (config.api_base, config.model, int(config.dimension or 0), digest)


def _cache_get(key: tuple[str, str, int, str]) -> Optional[list[float]]:
    if settings.EMBEDDING_CACHE_MAX_ITEMS <= 0:
        return None
    with _CACHE_LOCK:
        vector = _CACHE.get(key)
        if vector is not None:
            _CACHE.move_to_end(key)
        return vector


def _cache_put(key: tuple[str, str, int, str], vector: list[float]) -> None:
    limit = int(settings.EMBEDDING_CACHE_MAX_ITEMS or 0)
    if limit <= 0:
        return
    with _CACHE_LOCK:
        _CACHE[key] = vector
        _CACHE.move_to_end(key)
        while len(_CACHE) > limit:
            _CACHE.popitem(last=False)


def _is_local_base(api_base: str) -> bool:
    try:
        host = (urlparse(api_base).hostname or "").lower()
    except ValueError:
        return False
    return host in {"localhost", "127.0.0.1", "::1"} or api_base.rstrip("/") == str(
        settings.LOCAL_EMBEDDING_API_BASE or ""
    ).rstrip("/")


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量：按模型来源路由，带缓存、重试与批量自适应。"""
    if not texts:
        return []
    if config is None:
        raise RuntimeError(
            "没有解析到向量模型，无法做向量化："
            "请到「模型中心 → 向量模型」登记一个并设为默认"
        )
    api_base = active_api_base(config)
    if not api_base:
        raise RuntimeError("未配置向量服务地址，无法做向量化")

    keys = [_cache_key(text, config) for text in texts]
    # 同一批里可能有重复文本（标题、重复段落）：先按哈希去重，只算一次
    missing: "OrderedDict[tuple[str, str, int, str], str]" = OrderedDict()
    for key, text in zip(keys, texts):
        if key in missing:
            continue
        if _cache_get(key) is None:
            missing[key] = text

    computed: dict[tuple[str, str, int, str], list[float]] = {}
    unique_texts = list(missing.values())
    unique_keys = list(missing.keys())

    # 本地 TEI 默认只收 4 条：先按安全批量切，避免第一批就整批 422。
    # 其它厂商把整批交给各自的客户端，让它们按自家上限（如智谱 64 条）分批，
    # 不要在这里统一压成 16 条降低效率。
    if _is_local_base(api_base):
        batch_size = min(
            max(1, int(settings.EMBEDDING_BATCH_SIZE or 1)),
            max(1, int(settings.EMBEDDING_LOCAL_BATCH_SIZE or 4)),
        )
        batches = [
            (
                unique_texts[start : start + batch_size],
                unique_keys[start : start + batch_size],
            )
            for start in range(0, len(unique_texts), batch_size)
        ]
    else:
        batches = [(unique_texts, unique_keys)]

    for batch_texts, batch_keys in batches:
        if not batch_texts:
            continue
        batch_vectors = _call_with_recovery(batch_texts, config)
        if len(batch_vectors) != len(batch_texts):
            raise RuntimeError(
                f"向量条数与请求不一致：请求 {len(batch_texts)}，返回 {len(batch_vectors)}"
            )
        for key, vector in zip(batch_keys, batch_vectors):
            computed[key] = vector
            _cache_put(key, vector)

    result: list[list[float]] = []
    for key in keys:
        vector = computed.get(key)
        if vector is None:
            vector = _cache_get(key)
        if vector is None:
            raise RuntimeError("向量化结果缺失，请检查向量服务返回")
        result.append(vector)
    return result
