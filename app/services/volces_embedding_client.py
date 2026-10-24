"""
火山引擎（Volcengine Ark）多模态向量化：doubao-embedding-vision 系列。

与阿里云 / 智谱同为「模型中心登记 → config_from_model 解析 → 按厂商路由」的
一条链路（见 embedding_router 的分流），本模块只负责火山这一家：

- 阿里云百炼：走 DashScope SDK（dashscope_embedding_client）
- 智谱：走 OpenAI 兼容 httpx + dimensions（zhipu_embedding_client）
- 本模块：走火山 Ark SDK 的 `multimodal_embeddings.create`（官方文档形态，
  端点 POST {base}/embeddings/multimodal）。

与另两家的差异在语义上明说：火山的多模态向量**一次调用对整组输入融合出一条
向量**（响应里的 `data` 是单个对象，不是数组）。所以知识库按 chunk 批量
向量化时，本模块是**逐条调用**——每个文本单独发一次请求，各得一个向量。
这也意味着 doubao-embedding-vision 天然适合「融合检索」，只是入库文本分块
这个场景我们逐条出向量，维度（登记值，目录里为 2048）逐条校验。

官方示例：

    from volcenginesdkarkruntime import Ark
    client = Ark(api_key=os.environ.get("ARK_API_KEY"))
    resp = client.multimodal_embeddings.create(
        model="doubao-embedding-vision-251215",
        input=[{"type": "text", "text": "天很蓝，海很深"}],
    )

其他模块的接法（与另两条链路一致）：

    record = ai_model_service.get_default_embedding_model(db, tenant_id=tenant_id)
    config = volces_embedding_client.config_from_model(record)
    vectors = volces_embedding_client.embed_texts(["一段文本"], config)

`tenant_id` 是归属参数（与另两条链路同约定）：向量写进哪个租户的集合，就必须用
哪个租户的模型。拿不到租户时不要省略它去「随便取一条默认」，那只认平台级记录。
"""
import logging
from typing import Optional

from app.core.config import settings
from app.services import endpoint_router
from app.services.embedding_client import (
    EmbeddingConfig,
    _active_config,
    config_from_model,
)

log = logging.getLogger(__name__)


def is_volces_base(api_base: str) -> bool:
    """这份配置指向的是不是火山引擎（Volcengine Ark）的服务。

    给 embedding_router 分家用：火山的地址走本模块，阿里云百炼走
    dashscope_embedding_client，智谱走 zhipu_embedding_client，其余走
    embedding_client 的通用 OpenAI 兼容接口。

    判据在 `endpoint_router.classify`：`ark.<region>.volces.com` 都算（原来
    硬编码 `ark.cn-beijing`，北京以外的地域会判不中），且按 hostname 匹配，
    不会把路径里带这串域的地址误认成火山。
    """
    return endpoint_router.classify(api_base).kind == endpoint_router.KIND_VOLCES


def is_configured(config: Optional[EmbeddingConfig] = None) -> bool:
    """与 embedding_client 同一口径：接口地址为空就当没接向量化服务。"""
    return bool(config is not None and config.api_base)


def _get_client(config: EmbeddingConfig):
    """惰性建 Ark 客户端：SDK 体积大，只在真的要用火山向量时才 import。

    与 pymilvus 的惰性导入同一个理由——没配 / 没装的机器不该被一个用不到的
    大依赖卡住启动。
    """
    try:
        from volcenginesdkarkruntime import Ark
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给一句能照着做的提示
        raise RuntimeError(
            "未安装火山引擎 Ark SDK（volcengine-python-sdk[ark]），无法做火山向量化"
        ) from exc
    return Ark(api_key=config.api_key.strip(), base_url=config.api_base.strip().rstrip("/"))


def _embed_one(text: str, config: EmbeddingConfig) -> list[float]:
    """单个文本的多模态向量：一次调用返回一条向量，并校验维度。

    响应结构（SDK 的 MultimodalEmbeddingResponse）：`resp.data` 是单个对象，
    取 `data.embedding` 即为该条向量。防御性兼容 data 为列表的情况。
    """
    client = _get_client(config)
    try:
        resp = client.multimodal_embeddings.create(
            model=config.model,
            input=[{"type": "text", "text": text}],
        )
    except Exception as exc:  # noqa: BLE001 - SDK 会抛自家异常，统一包上模型名再抛
        raise RuntimeError(
            f"火山多模态向量化调用失败（{config.model}）：{exc}"
        ) from exc

    data = getattr(resp, "data", None)
    # 类型定义上是单个对象；个别响应/版本可能包成列表，两种都认
    item = data[0] if isinstance(data, list) and data else data
    vector = getattr(item, "embedding", None)
    if not isinstance(vector, list) or not vector:
        raise RuntimeError(f"火山多模态向量化返回为空：model={config.model}")
    vector = [float(v) for v in vector]
    if config.dimension and len(vector) != config.dimension:
        raise RuntimeError(
            f"向量维度不符：模型 {config.model} 返回 {len(vector)} 维，"
            f"配置的维度是 {config.dimension}；请检查模型登记的维度与向量库集合是否一致"
        )
    return vector


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量（火山多模态路径），顺序与入参一致。

    config 是知识库（或模型中心默认）解析出的模型配置，必传（拿不到就报错，
    与另几条链路同一约束）。

    火山一次调用只出一条向量（对整组输入融合），所以逐条调用——每块各发一次
    请求。批大小参数（EMBEDDING_BATCH_SIZE）在这里不生效；文本切块归上游
    （text_chunker）管，这里只负责把切出的块换成各自维度的向量。
    """
    if not texts:
        return []
    active = _active_config(config)
    if not active.api_base:
        raise RuntimeError("未配置向量服务地址，无法做向量化")

    vectors: list[list[float]] = []
    for text in texts:
        vectors.append(_embed_one(text, active))
        log.debug("火山向量化进度：%d/%d", len(vectors), len(texts))

    log.info(
        "火山向量化完成：%d 条 模型=%s 维度=%d",
        len(vectors),
        active.model,
        active.dimension,
    )
    return vectors