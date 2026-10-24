"""
阿里云百炼（DashScope）文本向量化：走 SDK 原生调用，把登记维度通过 dimension
参数传给服务端。

与 embedding_client 的分工——两条链路各管一摊，配置却是同一份：

- embedding_client 走 OpenAI 兼容的 `POST {base}/embeddings`（httpx），覆盖本地
  部署（Xinference / TEI / vLLM）与其余云厂商；
- 本模块走 DashScope SDK（官方文档：
  https://docs.bailian.console.aliyun.com/zh/model-studio/embedding）。差异不在
  协议而在 **dimension 参数**：qwen3.7 / text-embedding-v4 / v3 这几个模型支持
  自定义输出维度，通用链路不带这个参数，手填的非默认档会拿到默认档的向量、与
  登记维度对不上，在维度校验那一步报错——知识库选了模型却导不进去。

配置直接复用 embedding_client.EmbeddingConfig：模型中心登记百炼向量模型时存的
地址是 OpenAI 兼容端点（`.../compatible-mode/v1`，见 model_catalog 里百炼那一项），
而 SDK 要的是同一个域名下的 `.../api/v1`——本模块在每次调用前自动换算（见
`_dashscope_api_base`），调用方不需要关心两套协议的地址差异，同一份配置既能走
OpenAI 兼容接口，也能走这里。

其他模块的接法（模型中心登记 → 解析 → 调用），与知识库解析文本向量同一条路：

    record = ai_model_service.get_default_embedding_model(db, tenant_id=tenant_id)
    config = dashscope_embedding_client.config_from_model(record)
    vectors = dashscope_embedding_client.embed_texts(["一段文本"], config)

`tenant_id` 是归属参数（与另三条链路同约定）：向量写进哪个租户的集合，就必须用
哪个租户的模型。拿不到租户时不要省略它去「随便取一条默认」，那只认平台级记录。
"""
import logging
from http import HTTPStatus
from typing import Any, Optional

import dashscope
from dashscope import TextEmbedding

from app.core.config import settings
from app.services import endpoint_router
# config_from_model 在这里转出去，与另两条链路（embedding_client /
# zhipu_embedding_client）保持同一套入口，调用方不必关心配置是从哪个模块解析的
from app.services.embedding_client import EmbeddingConfig, config_from_model

log = logging.getLogger(__name__)

# 文本向量模型的单请求条数上限（官方文档「模型规格」表里的「批次大小」）。
# 不在表里的手填模型取保守值 10：宁可多打一次请求，也别把整批撞在服务端的
# 批量限制上。async 系列走的是另一套异步接口，这里不列。
TEXT_BATCH_LIMITS: dict[str, int] = {
    "qwen3.7-text-embedding": 20,
    "qwen3.7-text-embedding-flash": 20,
    "text-embedding-v4": 10,
    "text-embedding-v3": 10,
    "text-embedding-v2": 25,
    "text-embedding-v1": 25,
}
DEFAULT_TEXT_BATCH_LIMIT = 10

# 支持自定义输出维度的模型（官方文档「模型规格」表）：qwen3.7 系列与 v4 / v3
# 都列了多档维度，调用时把登记维度通过 SDK 的 dimension 参数显式传上去，
# 返回向量与登记值（建集合的 schema 按它建）保持一致——手填的非默认档
# （见 ai_model_service 的维度口径）靠这一步真正生效。v2 / v1 / async 系列
# 维度固定（表格只有一档），文档没说接受这个参数——传了可能被拒，不传。
# 手填的模型名不猜：真不支持时登记维度与实际返回对不上，维度校验会兜住
DIMENSION_PARAM_MODELS = (
    "qwen3.7-text-embedding",
    "qwen3.7-text-embedding-flash",
    "text-embedding-v4",
    "text-embedding-v3",
)


def _dashscope_api_base(api_base: str) -> str:
    """把 OpenAI 兼容端点换算成 DashScope SDK 的原生端点。

    模型中心登记百炼向量模型时，地址来自厂商目录的 OpenAI 兼容模板
    （`https://{业务空间ID}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`）；
    SDK 要的是同一个域名下的 `.../api/v1`（官方文档的调用示例就是在
    `dashscope.base_http_api_url` 上设置这个地址）。北京 / 新加坡地域都一样，
    换的只是结尾那一段。

    实现已收到 `endpoint_router.dashscope_native_base`（文本 / 多模态与重排
    原先各有一份副本，一起合并）；这里保留函数名供调用点与测试沿用。
    """
    return endpoint_router.dashscope_native_base(api_base)


def is_dashscope_base(api_base: str) -> bool:
    """这份配置指向的是不是阿里云百炼（DashScope）的服务。

    给需要在两条向量化链路之间做路由的模块用：百炼的地址（含业务空间专属域名）
    走本模块，其余（本地部署、别家厂商）走 embedding_client 的 OpenAI 兼容接口。

    判据在 `endpoint_router.classify`：按 hostname 等值 / 后缀匹配，不再用
    `"aliyuncs.com" in api_base` 那种子串判断（子串会把路径里带这串域名的
    自建网关也算成阿里云）。
    """
    return endpoint_router.classify(api_base).kind in (
        endpoint_router.KIND_DASHSCOPE_NATIVE,
        endpoint_router.KIND_DASHSCOPE_COMPAT,
    )


def _active_config(config: Optional[EmbeddingConfig]) -> EmbeddingConfig:
    """与 embedding_client._active_config 同一口径：配置只由调用方给，没有兜底。"""
    if config is None:
        raise RuntimeError(
            "没有解析到向量模型，无法做向量化："
            "请到「模型中心 → 向量模型」登记一个并设为默认"
        )
    return config


def is_configured(config: Optional[EmbeddingConfig] = None) -> bool:
    """与 embedding_client 同一口径：接口地址为空就当没接向量化服务。"""
    return bool(config is not None and config.api_base)


def _apply_api_base(config: EmbeddingConfig) -> str:
    """把换算后的 SDK 端点写进 dashscope 模块全局，并返回它。

    DashScope SDK 只认模块级的 `dashscope.base_http_api_url`，发请求时才读取、
    不支持按调用传地址（见 SDK 源码 client/base_api.py 的 resolve_base_url），
    官方文档的示例也是这么设置的。每次调用前都写一遍：同一个进程里先后用不同
    业务空间的百炼模型时，各自都能生效；本项目的向量化调用在 worker 里是串行
    的，全局覆盖不构成竞态。
    """
    base = _dashscope_api_base(config.api_base)
    dashscope.base_http_api_url = base
    return base


def _parse_embeddings(
    resp: Any, expected: int, config: EmbeddingConfig, *, scope: str
) -> list[list[float]]:
    """从 SDK 响应里按 text_index 顺序取出向量，并校验条数与维度。

    响应结构（SDK 文档与示例的口径）：`resp.output["embeddings"]` 是一个列表，
    每项形如 `{"text_index": i, "embedding": [...]}`——向量字段叫 embedding、
    序号字段叫 text_index，与 OpenAI 协议的 data[].embedding/index 名字不同。

    与 embedding_client._parse_vectors 同一套口径：协议不保证 embeddings 的
    顺序，必须按每项自带的 text_index 重排（融合向量只有一个、可能不带
    text_index，缺省按 0 处理）；条数或维度不对直接报错，别把残缺的向量写进
    库里——向量库集合的 schema 按登记维度建，错维度的向量要等检索时才炸，
    离出错的地方隔了一整条链路。
    """
    if resp.status_code != HTTPStatus.OK:
        raise RuntimeError(
            f"{scope}返回 {resp.status_code}："
            f"{getattr(resp, 'code', '')} {getattr(resp, 'message', '')}".strip()
        )
    output = getattr(resp, "output", None)
    data = output.get("embeddings") if hasattr(output, "get") else None
    if not isinstance(data, list) or len(data) != expected:
        raise RuntimeError(
            f"{scope}返回条数不符：期望 {expected}，实际 "
            f"{len(data) if isinstance(data, list) else type(data).__name__}"
        )

    vectors: list[list[float]] = [[] for _ in range(expected)]
    for item in data:
        index = item.get("text_index", 0) if isinstance(item, dict) else 0
        vector = item.get("embedding") if isinstance(item, dict) else None
        if not isinstance(vector, list) or not vector:
            raise RuntimeError(f"{scope}第 {index} 条没有 embedding 字段")
        if not 0 <= index < expected:
            raise RuntimeError(f"{scope}返回了越界的 text_index：{index}")
        vectors[index] = [float(v) for v in vector]

    for index, vector in enumerate(vectors):
        if not vector:
            raise RuntimeError(f"{scope}漏了第 {index} 条")
        if config.dimension and len(vector) != config.dimension:
            raise RuntimeError(
                f"向量维度不符：模型 {config.model} 返回 {len(vector)} 维，"
                f"配置的维度是 {config.dimension}；请检查模型登记的维度与向量库集合是否一致"
            )
    return vectors


def _embed_text_batch(texts: list[str], config: EmbeddingConfig) -> list[list[float]]:
    """一个批次的文本向量化。SDK 的错误响应与异常都转成带上下文的 RuntimeError。

    支持自定义维度的模型（见 DIMENSION_PARAM_MODELS）把登记维度通过 dimension
    参数显式传上去：默认档传了与不传等价，手填的非默认档靠它才拿得到对应档位
    的向量，否则返回默认档、与登记值对不上。
    """
    _apply_api_base(config)
    try:
        resp = TextEmbedding.call(
            model=config.model,
            input=texts,
            # 留空时传 None，让 SDK 回落到 DASHSCOPE_API_KEY 环境变量
            api_key=config.api_key or None,
            **(
                {"dimension": config.dimension}
                if config.model in DIMENSION_PARAM_MODELS
                else {}
            ),
        )
    except Exception as exc:  # noqa: BLE001 - SDK 会抛自家异常，统一包上模型名再抛
        raise RuntimeError(
            f"阿里云向量化服务调用失败（{config.model}）：{exc}"
        ) from exc
    return _parse_embeddings(resp, len(texts), config, scope="向量化服务")


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量（DashScope SDK 原生调用），顺序与入参一致。

    config 是知识库（或模型中心默认）解析出的模型配置；不传时沿用 settings
    的 EMBEDDING_* 环境配置，与 embedding_client.embed_texts 同一套兜底。
    分批发送：批大小取 settings.EMBEDDING_BATCH_SIZE 与该模型已知批量上限的
    较小者，一次塞太多会撞服务端的单请求条数限制。
    """
    if not texts:
        return []
    active = _active_config(config)
    if not active.api_base:
        raise RuntimeError("未配置向量服务地址，无法做向量化")

    batch_size = min(
        max(1, settings.EMBEDDING_BATCH_SIZE),
        TEXT_BATCH_LIMITS.get(active.model, DEFAULT_TEXT_BATCH_LIMIT),
    )
    vectors: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        vectors.extend(_embed_text_batch(batch, active))
        log.debug("向量化进度：%d/%d", len(vectors), len(texts))

    log.info(
        "向量化完成：%d 条 模型=%s 维度=%d",
        len(vectors),
        active.model,
        active.dimension,
    )
    return vectors
