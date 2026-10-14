"""
文本向量化：把分块文本送给向量模型换成向量。

走 OpenAI 兼容的 `POST {base}/embeddings` 接口，Xinference / TEI / vLLM /
one-api / 硅基流动这些都认这套协议。

阿里云百炼（aliyuncs.com）是唯一的例外：它的向量模型只保留 DashScope SDK
一种调用方式，`embed_texts` 会把这类地址转交 `dashscope_embedding_client`，
不会落在这里的 OpenAI 兼容接口上。

用哪套服务**只由调用方决定**：知识库（或模型中心的默认）解析出的模型配置通过
`EmbeddingConfig` 传进来，没有第二个来源 —— 拿不到配置就是上游没解析到模型，
直接报错（见 `_active_config`），不再回落环境变量。全局共享、没有知识库上下文的
调用方（静态本体、概念对齐、宏观图谱）固定用本地部署的 bge-m3（`local_model_config`）。
只在 worker 里被用到（经各索引器），API 进程不碰。
"""
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

import httpx

from app.core.config import settings

if TYPE_CHECKING:
    from app.models.ai_model import AiModel

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmbeddingConfig:
    """一次向量化调用要用的服务信息。

    api_base 为空串表示「没接向量化服务」，is_configured 据此判定。
    """

    api_base: str
    api_key: str
    model: str
    dimension: int


def config_from_model(record: "AiModel") -> EmbeddingConfig:
    """把模型中心登记的一条向量模型记录转成调用配置。

    记录上没填维度时按 settings.EMBEDDING_DIM 处理，与既有集合保持一致。
    """
    return EmbeddingConfig(
        api_base=record.api_base.strip(),
        api_key=record.api_key.strip(),
        model=record.model_name,
        dimension=record.dimension or settings.EMBEDDING_DIM,
    )


def _active_config(config: Optional[EmbeddingConfig]) -> EmbeddingConfig:
    """生效的向量化配置：必须是调用方解析出来的那一份。

    这里以前会在 config 为 None 时回落 settings 里的 EMBEDDING_API_BASE 等环境变量。
    那条兜底已删除：同一个「用哪个模型向量化」有两个来源，出问题时要同时怀疑两处，
    而且环境变量那一份绕过了模型中心（维度不经目录校验）。现在拿不到 config 就是
    上游没解析到模型 —— 属于配置缺失，直接报错比静默换个模型算向量更好定位。
    """
    if config is None:
        raise RuntimeError(
            "没有解析到向量模型，无法做向量化："
            "请到「模型中心 → 向量模型」登记一个并设为默认"
        )
    return config


def local_model_config() -> EmbeddingConfig:
    """本地部署的 bge-m3 的调用配置（模型中心「本地部署」那条路径）。

    给**全局共享、拿不到知识库上下文**的调用方用：静态本体的概念向量、概念对齐、
    宏观洞察图谱的文本向量化。这些向量写进图谱后长期不再重算，必须始终出自同一台
    常驻服务，所以固定用本地模型，而不是跟着某个知识库选的模型走。

    模型名与维度取自厂商目录（`LOCAL_EMBEDDING_MODELS`，与前端「私有模型」那条
    路径同源），地址取自配置项 `LOCAL_EMBEDDING_API_BASE`。
    """
    from app.services import model_catalog

    choice = model_catalog.LOCAL_EMBEDDING_MODELS[0]
    return EmbeddingConfig(
        api_base=settings.LOCAL_EMBEDDING_API_BASE.strip(),
        api_key="",
        model=choice.value,
        dimension=choice.dimension,
    )


def is_configured(config: Optional[EmbeddingConfig] = None) -> bool:
    """接口地址为空就当没接向量化服务，上层跳过整个索引步骤。

    config 为 None 表示上游没解析到向量模型 —— 这里**按未配置处理而不是抛异常**：
    导入流程要靠它把任务走完、把状态标成「未向量化」（见
    import_task_service._vectorization_ready），不能因为没登记模型就整个导入失败。
    真到要算向量的那一步才由 `_active_config` 报错。
    """
    return bool(config is not None and config.api_base)


def unreachable_hint(config: Optional[EmbeddingConfig]) -> str:
    """把「向量化不可用」包装成**可操作**的提示：指出是哪个模型、哪个地址。

    为什么需要它：以前失败只报一句「向量化服务不可达（<endpoint>）：...」，
    用户**无法区分**「服务没启动」和「配置指错了」—— 实测会被误判成「文档坏了」
    或「系统坏了」，只能靠翻代码定位。这里把模型名与登记地址一起摆出来，并给出
    两条明确的出路，让不写代码的人也能自己处理。

    调用方负责补上「哪个知识库」这类上下文（见
    import_task_service._vectorization_failure_message）。
    """
    if config is None:
        return (
            "没有解析到可用的向量模型 —— 请到「模型中心 → 向量模型」登记一个并设为默认，"
            "或在知识库设置里为这个库指定一个向量模型"
        )
    return (
        f"向量模型 {config.model}（{config.api_base}）调用失败 —— "
        "请确认该服务已启动且地址可达，或到「模型中心 → 向量模型」改绑其他模型"
    )


def _headers(config: EmbeddingConfig) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    return headers


def _parse_vectors(
    payload: Any, expected: int, config: EmbeddingConfig
) -> list[list[float]]:
    """从响应里按 index 顺序取出向量。

    OpenAI 协议不保证 data 的顺序，必须按每项自带的 index 重排；
    条数或维度不对就直接报错，别把残缺的向量写进库里。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or len(data) != expected:
        raise RuntimeError(
            f"向量化服务返回条数不符：期望 {expected}，实际 "
            f"{len(data) if isinstance(data, list) else type(data).__name__}"
        )

    vectors: list[list[float]] = [[] for _ in range(expected)]
    for item in data:
        index = item.get("index", 0) if isinstance(item, dict) else 0
        embedding = item.get("embedding") if isinstance(item, dict) else None
        if not isinstance(embedding, list) or not embedding:
            raise RuntimeError(f"向量化服务第 {index} 条没有 embedding 字段")
        if not 0 <= index < expected:
            raise RuntimeError(f"向量化服务返回了越界的 index：{index}")
        vectors[index] = [float(v) for v in embedding]

    for index, vector in enumerate(vectors):
        if not vector:
            raise RuntimeError(f"向量化服务漏了第 {index} 条")
        if len(vector) != config.dimension:
            raise RuntimeError(
                f"向量维度不符：模型 {config.model} 返回 {len(vector)} 维，"
                f"配置的维度是 {config.dimension}；请检查模型登记的维度与向量库集合是否一致"
            )
    return vectors


def _embed_batch(texts: list[str], config: EmbeddingConfig) -> list[list[float]]:
    """一个批次的请求。网络错误和非 2xx 都转成带上下文的 RuntimeError。"""
    endpoint = f"{config.api_base.rstrip('/')}/embeddings"
    try:
        response = httpx.post(
            endpoint,
            headers=_headers(config),
            json={
                "model": config.model,
                "input": texts,
                # 默认可能返回 base64，显式要浮点数组
                "encoding_format": "float",
            },
            timeout=settings.EMBEDDING_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"向量化服务返回 {exc.response.status_code}："
            f"{exc.response.text.strip()[:300]}"
        ) from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"向量化服务不可达（{endpoint}）：{exc}") from exc
    except ValueError as exc:  # json 解析失败
        raise RuntimeError(f"向量化服务返回的不是 JSON：{exc}") from exc

    return _parse_vectors(payload, len(texts), config)


def embed_texts(
    texts: list[str], config: Optional[EmbeddingConfig] = None
) -> list[list[float]]:
    """把一批文本换成向量，顺序与入参一致。

    config 是知识库（或模型中心默认）解析出的模型配置，必传 —— 拿不到就直接
    报错（见 `_active_config`）。分批发送：一次塞太多既容易超时，也可能超过
    服务端的单请求上限。

    阿里云百炼的地址不在这里处理：一律转交 dashscope_embedding_client 走
    DashScope SDK（见下方注释）。
    """
    if not texts:
        return []
    active = _active_config(config)
    if not active.api_base:
        raise RuntimeError("未配置向量服务地址，无法做向量化")

    # 阿里云百炼的向量模型只保留 DashScope SDK 一种调用方式：拦在这里转交
    # dashscope_embedding_client（它会把登记的 compatible-mode 地址换算成
    # `.../api/v1`，并按模型决定是否传 dimension），不会落到下面的 OpenAI
    # 兼容接口。函数内导入：dashscope_embedding_client 反向依赖本模块的
    # EmbeddingConfig / config_from_model，顶层导入会成环。
    from app.services import dashscope_embedding_client

    if dashscope_embedding_client.is_dashscope_base(active.api_base):
        return dashscope_embedding_client.embed_texts(texts, active)

    batch_size = max(1, settings.EMBEDDING_BATCH_SIZE)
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
