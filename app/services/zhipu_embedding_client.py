"""
智谱（BigModel / GLM）文本向量化：OpenAI 兼容协议 + dimensions 维度对齐。

三条向量化链路共用同一份配置（模型中心登记的记录经 `config_from_model` 解析成
`EmbeddingConfig`），各管一摊：

- `embedding_client`：通用的 OpenAI 兼容 `POST {base}/embeddings`（httpx），覆盖
  本地部署（Xinference / TEI / vLLM）与其余云厂商。智谱的接口在协议上也是
  OpenAI 兼容的，纯协议层面走它也能调通；
- `dashscope_embedding_client`：阿里云百炼的文本向量走 DashScope SDK 原生调用，
  差异在 **dimension 参数**（qwen3.7 / v4 / v3 支持自定义输出维度）；
- 本模块：智谱专属路径。与通用链路的差异不在协议，在 **dimensions 参数**——
  embedding-3 支持自定义输出维度（256/512/1024/2048，默认 2048），调用时把
  登记的维度显式传上去，返回的向量就被锁在登记值上：模型中心登记什么维度，
  按登记维度建的向量库集合与实际拿到的向量就一定一致。

  手填的模型名（见 ai_model_service 的维度口径）尤其靠这一步：用户填的维度
  不再是「登记了但调不到」的纸面值，而是真正生效的请求参数；填了不支持的
  档位（如 999）会在这里直接收到服务端报错，而不是等错维度的向量写进库、
  检索时才炸。

官方文档：https://docs.bigmodel.cn/api-reference/模型-api/文本嵌入
（端点 POST https://open.bigmodel.cn/api/paas/v4/embeddings，Bearer 认证，
响应为 OpenAI 形态的 data[]，每项带 index 与 embedding）。

其他模块的接法（模型中心登记 → 解析 → 调用），与另两条链路同一条路：

    record = ai_model_service.get_default_embedding_model(db, tenant_id=tenant_id)
    config = zhipu_embedding_client.config_from_model(record)
    vectors = zhipu_embedding_client.embed_texts(["一段文本"], config)

`tenant_id` 是归属参数（与另两条链路同约定）：向量写进哪个租户的集合，就必须用
哪个租户的模型。拿不到租户时不要省略它去「随便取一条默认」，那只认平台级记录。
"""
import logging
from typing import Optional

import httpx

from app.core.config import settings
# 响应结构与鉴权方式和通用链路完全同源（智谱就是 OpenAI 兼容协议），请求头、
# 按 index 重排与维度校验、环境配置兜底直接复用 embedding_client 的实现，
# 不另抄一份；本模块的差异点（dimensions）见 _embed_batch
from app.services.embedding_client import (
    EmbeddingConfig,
    _active_config,
    _headers,
    _parse_vectors,
    config_from_model,
)

log = logging.getLogger(__name__)

# 智谱单请求最多带多少条文本。官方文档口径：embedding-3 的数组最大 64 条
# （embedding-2 限的是数组总 token 不是条数，64 对它同样安全）。settings 的
# 批量更小时用 settings 的——分批节奏本来就归它管，这里只兜住服务端上限
ZHIPU_BATCH_LIMIT = 64

# 支持 dimensions 参数的模型（官方文档）：embedding-3 可选 256/512/1024/2048。
# embedding-2 固定 1024，文档没说它接受这个参数——传了可能被拒，不传。
# 手填的模型名不猜：真不支持时登记维度与实际返回对不上，_parse_vectors 的
# 维度校验会兜住
DIMENSIONS_MODELS = ("embedding-3",)


def is_zhipu_base(api_base: str) -> bool:
    """这份配置指向的是不是智谱（BigModel）的服务。

    给需要在几条向量化链路之间做路由的模块用：智谱的地址走本模块（调用时
    对齐 dimensions），阿里云百炼走 dashscope_embedding_client，其余（本地
    部署、别家厂商）走 embedding_client 的通用 OpenAI 兼容接口。
    """
    return "open.bigmodel.cn" in api_base


def is_configured(config: Optional[EmbeddingConfig] = None) -> bool:
    """与 embedding_client 同一口径：接口地址为空就当没接向量化服务。"""
    return bool(_active_config(config).api_base)


def _embed_batch(texts: list[str], config: EmbeddingConfig) -> list[list[float]]:
    """一个批次的请求。网络错误和非 2xx 都转成带上下文的 RuntimeError。

    与 embedding_client._embed_batch 的唯一差异：embedding-3 把登记的维度
    通过 dimensions 显式传给服务端，见模块 docstring。
    """
    endpoint = f"{config.api_base.rstrip('/')}/embeddings"
    body: dict = {
        "model": config.model,
        "input": texts,
        # 与 embedding_client 同一个理由：显式要浮点数组，别让服务端默认 base64
        "encoding_format": "float",
    }
    if config.model in DIMENSIONS_MODELS:
        body["dimensions"] = config.dimension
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
            f"智谱向量化服务返回 {exc.response.status_code}："
            f"{exc.response.text.strip()[:300]}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"智谱向量化服务不可达（{endpoint}）：{exc}") from exc
    except ValueError as exc:  # json 解析失败
        raise RuntimeError(f"智谱向量化服务返回的不是 JSON：{exc}") from exc

    return _parse_vectors(payload, len(texts), config)


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量（智谱专属路径），顺序与入参一致。

    config 是知识库（或模型中心默认）解析出的模型配置；不传时沿用 settings
    的 EMBEDDING_* 环境配置，与 embedding_client.embed_texts 同一套兜底。
    分批大小取 settings.EMBEDDING_BATCH_SIZE 与智谱单请求上限（64 条）的
    较小者。embedding-3 的单条文本上限 3072 token、embedding-2 是 512——
    超长文本会收到服务端报错并原样透传，切块归上游（text_chunker）管。
    """
    if not texts:
        return []
    active = _active_config(config)
    if not active.api_base:
        raise RuntimeError("未配置向量服务地址，无法做向量化")

    batch_size = min(max(1, settings.EMBEDDING_BATCH_SIZE), ZHIPU_BATCH_LIMIT)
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
