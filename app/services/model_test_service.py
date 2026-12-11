"""模型「接入测试」：用最小请求验证地址 / 密钥 / 模型名是否可用。

设计原则：

- **只发一次最小请求**：向量模型发一条短文本，对话模型发一句「请回复 ok」，
  重排模型给两条候选。目的只是连通性与鉴权，不考察生成质量，也不消耗额度；
- **同步、短超时**（`settings.MODEL_TEST_TIMEOUT`）：这是管理员点按钮当场等结果的
  操作，不能像入库任务那样挂几分钟；
- **错误必须脱敏**：返回给前端 / 落库的文案里不能出现 API Key，也不能把服务端
  原始响应整段带出来，只保留状态码与截断后的摘要；
- **不跟随重定向**：httpx 的 `post` 默认不跟随，避免把带鉴权的请求转发到别的地址。
"""
import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

import httpx

from app.core.config import settings
from app.models.ai_model import (
    MODEL_TYPE_EMBEDDING,
    MODEL_TYPE_LLM,
    MODEL_TYPE_RERANK,
    MODEL_TYPE_VLM,
    AiModel,
)
from app.models.ai_model_access import ModelTestResult
from app.services import dashscope_embedding_client, embedding_client, rerank_client

log = logging.getLogger(__name__)

_ERROR_LIMIT = 500


@dataclass
class TestOutcome:
    success: bool
    http_status: Optional[int]
    latency_ms: int
    error: str = ""


def _headers(record: AiModel) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if (record.api_key or "").strip():
        headers["Authorization"] = f"Bearer {record.api_key.strip()}"
    return headers


def _endpoint(base: str, suffix: str) -> str:
    clean = (base or "").strip().rstrip("/")
    if clean.endswith(suffix):
        return clean
    return f"{clean}{suffix}"


def _sanitize(message: object, record: AiModel) -> str:
    """去掉密钥、压缩空白、截断到列宽以内。"""
    text = str(message or "").strip()
    key = (record.api_key or "").strip()
    if key:
        text = text.replace(key, "***")
    text = re.sub(r"\s+", " ", text)
    return text[:_ERROR_LIMIT]


def _failure_message(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        body = ""
        try:
            body = exc.response.text[:300]
        except Exception:  # noqa: BLE001 - 响应体读不到就只报状态码
            body = ""
        return f"HTTP {exc.response.status_code}：{body or exc.response.reason_phrase}"
    if isinstance(exc, httpx.HTTPError):
        return f"网络请求失败：{exc}"
    return f"{type(exc).__name__}：{exc}"


def _test_embedding(record: AiModel) -> Optional[int]:
    """向量模型：OpenAI 兼容 /embeddings；百炼走 SDK 原生调用。"""
    config = embedding_client.config_from_model(record)
    if dashscope_embedding_client.is_dashscope_base(record.api_base):
        vectors = dashscope_embedding_client.embed_texts(["接入测试"], config)
        if not vectors or not vectors[0]:
            raise RuntimeError("向量化服务返回了空向量")
        return 200

    response = httpx.post(
        _endpoint(record.api_base, "/embeddings"),
        headers=_headers(record),
        json={"model": record.model_name, "input": ["接入测试"]},
        timeout=settings.MODEL_TEST_TIMEOUT,
        trust_env=settings.LLM_TRUST_ENV,
    )
    response.raise_for_status()
    data = response.json()
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise RuntimeError("向量化服务返回里没有 data 列表")
    return response.status_code


def _test_chat(record: AiModel) -> Optional[int]:
    """LLM / VLM：OpenAI 兼容 /chat/completions 的最小请求。"""
    response = httpx.post(
        _endpoint(record.api_base, "/chat/completions"),
        headers=_headers(record),
        json={
            "model": record.model_name,
            "messages": [{"role": "user", "content": "请回复 ok"}],
            "max_tokens": 8,
            "stream": False,
        },
        timeout=settings.MODEL_TEST_TIMEOUT,
        trust_env=settings.LLM_TRUST_ENV,
    )
    response.raise_for_status()
    return response.status_code


def _test_rerank(record: AiModel) -> Optional[int]:
    """重排：百炼原生协议 / 通用协议，与 rerank_client 共用一套构造。"""
    config = rerank_client._config_from_parts(  # noqa: SLF001 - 同模块族的配置规则
        api_base=record.api_base,
        api_key=record.api_key,
        model=record.model_name,
        timeout=settings.MODEL_TEST_TIMEOUT,
        source="model_test",
    )
    if config is None:
        raise RuntimeError("重排模型缺少接口地址或模型名")
    payload = rerank_client._payload(config, "接入测试", ["测试文档一", "测试文档二"])  # noqa: SLF001
    response = httpx.post(
        config.api_url,
        headers=_headers(record),
        json=payload,
        timeout=settings.MODEL_TEST_TIMEOUT,
        trust_env=settings.LLM_TRUST_ENV,
    )
    response.raise_for_status()
    return response.status_code


def run_test(record: AiModel) -> TestOutcome:
    """执行一次接入测试，任何异常都转成结果对象，不向调用方抛。"""
    started = time.monotonic()
    http_status: Optional[int] = None
    try:
        if record.model_type == MODEL_TYPE_EMBEDDING:
            http_status = _test_embedding(record)
        elif record.model_type in (MODEL_TYPE_LLM, MODEL_TYPE_VLM):
            http_status = _test_chat(record)
        elif record.model_type == MODEL_TYPE_RERANK:
            http_status = _test_rerank(record)
        else:
            raise RuntimeError(f"不支持的模型用途：{record.model_type}")
        latency = int((time.monotonic() - started) * 1000)
        log.info(
            "模型接入测试成功：id=%s 类型=%s 模型=%s 耗时=%sms",
            record.id, record.model_type, record.model_name, latency,
        )
        return TestOutcome(True, http_status, latency)
    except Exception as exc:  # noqa: BLE001 - 测试失败要落记录，不能抛给端点
        latency = int((time.monotonic() - started) * 1000)
        if isinstance(exc, httpx.HTTPStatusError):
            http_status = exc.response.status_code
        message = _sanitize(_failure_message(exc), record)
        log.warning(
            "模型接入测试失败：id=%s 类型=%s 原因=%s",
            record.id, record.model_type, message,
        )
        return TestOutcome(False, http_status, latency, message)


def execute_and_record(
    db, record: AiModel, *, tenant_id: int, tested_by: int
) -> ModelTestResult:
    """跑一次测试并落库，返回记录。"""
    outcome = run_test(record)
    row = ModelTestResult(
        tenant_id=int(tenant_id),
        model_id=int(record.id),
        tested_by=int(tested_by),
        success=outcome.success,
        http_status=outcome.http_status,
        latency_ms=outcome.latency_ms,
        error=outcome.error,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row
