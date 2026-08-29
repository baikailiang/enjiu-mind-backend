"""
文本向量化：把分块文本送给 bge-m3 换成向量。

模型不在本进程里跑，走 OpenAI 兼容的 `POST {base}/embeddings` 接口，
Xinference / TEI / vLLM / one-api / 硅基流动这些都认这套协议，
换服务只改 EMBEDDING_API_BASE 和 EMBEDDING_MODEL，代码不用动。

只在 worker 里被用到（经 `audio_indexer`），API 进程不碰。
"""
import logging
from typing import Any

import httpx

from app.core.config import settings

log = logging.getLogger(__name__)


def is_configured() -> bool:
    """没配 EMBEDDING_API_BASE 就当没接向量化服务，上层跳过整个索引步骤。"""
    return bool(settings.EMBEDDING_API_BASE.strip())


def _endpoint() -> str:
    """拼 embeddings 接口地址，容忍 base 末尾带不带斜杠。"""
    return f"{settings.EMBEDDING_API_BASE.strip().rstrip('/')}/embeddings"


def _headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = settings.EMBEDDING_API_KEY.strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _parse_vectors(payload: Any, expected: int) -> list[list[float]]:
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

    dim = settings.EMBEDDING_DIM
    for index, vector in enumerate(vectors):
        if not vector:
            raise RuntimeError(f"向量化服务漏了第 {index} 条")
        if len(vector) != dim:
            raise RuntimeError(
                f"向量维度不符：EMBEDDING_DIM={dim}，服务返回 {len(vector)}；"
                f"请确认 EMBEDDING_MODEL={settings.EMBEDDING_MODEL} 与维度配置一致"
            )
    return vectors


def _embed_batch(texts: list[str]) -> list[list[float]]:
    """一个批次的请求。网络错误和非 2xx 都转成带上下文的 RuntimeError。"""
    try:
        response = httpx.post(
            _endpoint(),
            headers=_headers(),
            json={
                "model": settings.EMBEDDING_MODEL,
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
        raise RuntimeError(f"向量化服务不可达（{_endpoint()}）：{exc}") from exc
    except ValueError as exc:  # json 解析失败
        raise RuntimeError(f"向量化服务返回的不是 JSON：{exc}") from exc

    return _parse_vectors(payload, len(texts))


def embed_texts(texts: list[str]) -> list[list[float]]:
    """把一批文本换成向量，顺序与入参一致。

    分批发送：一次塞太多既容易超时，也可能超过服务端的单请求上限。
    """
    if not texts:
        return []
    if not is_configured():
        raise RuntimeError("未配置 EMBEDDING_API_BASE，无法做向量化")

    batch_size = max(1, settings.EMBEDDING_BATCH_SIZE)
    vectors: list[list[float]] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        vectors.extend(_embed_batch(batch))
        log.debug("向量化进度：%d/%d", len(vectors), len(texts))

    log.info(
        "向量化完成：%d 条 模型=%s 维度=%d",
        len(vectors),
        settings.EMBEDDING_MODEL,
        settings.EMBEDDING_DIM,
    )
    return vectors
