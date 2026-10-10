"""
百度千帆（Qianfan）向量化：OpenAI 兼容的 /v2/embeddings。

与智谱、火山、阿里云同属「模型中心登记 → config_from_model 解析 → 按厂商路由」
的链路（见 embedding_router 的分流），本模块只负责百度这一家。

协议上百度千帆 v2 就是 OpenAI 兼容（`POST {base}/embeddings`，Bearer 鉴权，
响应 `data[]` 每项带 index 与 embedding），没有智谱 embedding-3 那种自定义
维度参数——embedding-v1 等模型维度固定（目录里 embedding-v1 为 384）。所以本
模块与通用链路（embedding_client）几乎无差别，单独成模块的理由与智谱一样：
让厂商路由显式、给「单批文本数上限 16」这类厂商限制一个落点，错误信息带上
「百度向量化服务」前缀便于排查。

官方文档：POST https://qianfan.baidubce.com/v2/embeddings
- 鉴权：Authorization: Bearer <api_key>
- 单批文本数：embedding-v1 / bge-large 等不超过 16；tao-8k 只允许 1 条
- 支持模型：embedding-v1 / bge-large-zh / bge-large-en / tao-8k /
  Qwen3-Embedding-0.6B / 4B / gme-Qwen2-VL-2B-Instruct 等

其他模块的接法（与另几条链路一致）：

    record = ai_model_service.get_default_embedding_model(db, tenant_id=tenant_id)
    config = baidu_embedding_client.config_from_model(record)
    vectors = baidu_embedding_client.embed_texts(["一段文本"], config)

`tenant_id` 是归属参数（与另几条链路同约定）：向量写进哪个租户的集合，就必须用
哪个租户的模型。拿不到租户时不要省略它去「随便取一条默认」，那只认平台级记录。
"""
import logging
from typing import Optional

import httpx

from app.core.config import settings
from app.services.embedding_client import (
    EmbeddingConfig,
    _active_config,
    _headers,
    _parse_vectors,
    config_from_model,
)

log = logging.getLogger(__name__)

# 百度单请求最多带多少条文本。官方口径：embedding-v1 / bge 等不超过 16，
# tao-8k 只允许 1（那种模型极少用，真碰到会收到服务端报错并原样透传）。
# settings 的批量更小时用 settings 的
BAIDU_BATCH_LIMIT = 16


def is_baidu_base(api_base: str) -> bool:
    """这份配置指向的是不是百度千帆（Qianfan）的服务。

    给 embedding_router 分家用：百度的地址走本模块，阿里云百炼走
    dashscope_embedding_client，火山走 volces_embedding_client，智谱走
    zhipu_embedding_client，其余走 embedding_client 通用 OpenAI 兼容接口。
    """
    return "qianfan.baidubce.com" in api_base


def is_configured(config: Optional[EmbeddingConfig] = None) -> bool:
    """与 embedding_client 同一口径：接口地址为空就当没接向量化服务。"""
    return bool(_active_config(config).api_base)


def _embed_batch(texts: list[str], config: EmbeddingConfig) -> list[list[float]]:
    """一个批次的请求。网络错误和非 2xx 都转成带上下文的 RuntimeError。

    百度 v2 无自定义维度参数，请求体与通用链路一致（显式要 float 数组）。
    """
    endpoint = f"{config.api_base.rstrip('/')}/embeddings"
    body: dict = {
        "model": config.model,
        "input": texts,
        # 与 embedding_client 同一个理由：显式要浮点数组，别让服务端默认 base64
        "encoding_format": "float",
    }
    try:
        response = httpx.post(
            endpoint,
            headers=_headers(config),
            json=body,
            timeout=settings.EMBEDDING_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"百度向量化服务返回 {exc.response.status_code}："
            f"{exc.response.text.strip()[:300]}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"百度向量化服务不可达（{endpoint}）：{exc}") from exc
    except ValueError as exc:  # json 解析失败
        raise RuntimeError(f"百度向量化服务返回的不是 JSON：{exc}") from exc

    return _parse_vectors(payload, len(texts), config)


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量（百度千帆路径），顺序与入参一致。

    config 是知识库（或模型中心默认）解析出的模型配置；不传时沿用 settings
    的 EMBEDDING_* 环境配置，与另几条链路同一套兜底。
    分批大小取 settings.EMBEDDING_BATCH_SIZE 与百度单请求上限（16 条）的
    较小者。
    """
    if not texts:
        return []
    active = _active_config(config)
    if not active.api_base:
        raise RuntimeError("未配置向量服务地址，无法做向量化")

    batch_size = min(max(1, settings.EMBEDDING_BATCH_SIZE), BAIDU_BATCH_LIMIT)
    vectors: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        vectors.extend(_embed_batch(batch, active))
        log.debug("向量化进度：%d/%d", len(vectors), len(texts))

    log.info(
        "向量化完成：%d 条 模型=%s 维度=%d",
        len(vectors),
        active.model,
        active.dimension,
    )
    return vectors