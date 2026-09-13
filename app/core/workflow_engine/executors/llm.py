"""
LLM 节点执行器 + 共享调用层。

密钥解析优先级：节点配置 api_key > 环境变量 VLM_{PROVIDER}_API_KEY（与项目
vlm_client 同一套配置约定，本模块只读 settings，不修改其值）。
`resolve_llm_config` / `chat_completion` 供问题分类器、参数提取器等节点复用。
"""
import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from app.core.config import settings
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
    TokenUsage,
)

_DEFAULT_TIMEOUT = 120.0
_MAX_TIMEOUT = 600.0

# 常见厂商的 OpenAI 兼容 base（未配置 api_base 时的兜底）
VENDOR_DEFAULT_BASES = {
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "zhipu": "https://open.bigmodel.cn/api/paas/v4",
    "deepseek": "https://api.deepseek.com/v1",
    "moonshot": "https://api.moonshot.cn/v1",
    "doubao": "https://ark.cn-beijing.volces.com/api/v3",
    "siliconflow": "https://api.siliconflow.cn/v1",
    "openai": "https://api.openai.com/v1",
}


@dataclass
class LlmConfig:
    provider: str
    model: str
    api_base: str
    api_key: str


def resolve_llm_config(
    *,
    provider: str = "custom",
    model: str = "",
    api_base: str = "",
    api_key: str = "",
    node_id: str = "",
) -> LlmConfig:
    """解析 LLM 连接配置并快速失败（错误码 LLM_CONFIG_ERROR）。"""
    provider = str(provider or "custom").strip().lower()
    model = str(model or "").strip() or _env(f"VLM_{provider.upper()}_MODEL", provider)
    api_base = (
        str(api_base or "").strip()
        or _env(f"VLM_{provider.upper()}_API_BASE", provider)
        or VENDOR_DEFAULT_BASES.get(provider, "")
    )
    api_key = str(api_key or "").strip() or _env(f"VLM_{provider.upper()}_API_KEY", provider)
    if not model:
        raise ClassifiedError(
            ErrorCode.LLM_CONFIG_ERROR,
            f"LLM 节点 {node_id or '(llm)'} 未配置模型，且环境变量 VLM_{provider.upper()}_MODEL 为空",
        )
    if not api_key:
        raise ClassifiedError(
            ErrorCode.LLM_CONFIG_ERROR,
            f"LLM 节点 {node_id or '(llm)'} 缺少 API Key：请在节点中填写，或配置环境变量 VLM_{provider.upper()}_API_KEY",
        )
    if not api_base:
        raise ClassifiedError(
            ErrorCode.LLM_CONFIG_ERROR,
            f"LLM 节点 {node_id or '(llm)'} 无法确定 API 地址（provider={provider}，可配置节点 api_base）",
        )
    return LlmConfig(provider=provider, model=model, api_base=api_base, api_key=api_key)


async def chat_completion(
    cfg: LlmConfig,
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.7,
    max_tokens: Optional[int] = None,
    timeout: float = _DEFAULT_TIMEOUT,
    stream: bool = False,
    emit_delta: Callable[[str], None] = lambda _t: None,
    client_factory: Optional[Callable[[], httpx.AsyncClient]] = None,
) -> tuple[str, TokenUsage, Optional[str]]:
    """调用 OpenAI 兼容 chat/completions。返回 (text, usage, finish_reason)。

    非默认传输（测试）可通过 client_factory 注入。
    """
    body: dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "temperature": temperature,
        "stream": stream,
    }
    if max_tokens:
        body["max_tokens"] = int(max_tokens)
    if stream:
        body["stream_options"] = {"include_usage": True}

    url = cfg.api_base.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"}

    text_parts: list[str] = []
    usage = TokenUsage()
    finish_reason: Optional[str] = None

    def _absorb(chunk: dict[str, Any]) -> None:
        nonlocal finish_reason
        choices = chunk.get("choices") or []
        delta = ""
        if choices:
            delta_obj = choices[0].get("delta") or choices[0].get("message") or {}
            delta = delta_obj.get("content") or ""
        if delta:
            text_parts.append(delta)
            emit_delta(delta)
        u = chunk.get("usage")
        if isinstance(u, dict):
            if u.get("prompt_tokens") is not None:
                usage.prompt_tokens = int(u["prompt_tokens"])
            if u.get("completion_tokens") is not None:
                usage.completion_tokens = int(u["completion_tokens"])
            elif u.get("total_tokens") is not None:
                usage.completion_tokens = int(u["total_tokens"]) - usage.prompt_tokens
        for choice in choices:
            if choice.get("finish_reason"):
                finish_reason = choice["finish_reason"]

    def _raise(resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.read().decode("utf-8", errors="replace")[:500]
            except Exception:  # noqa: BLE001
                detail = resp.reason_phrase
            raise ClassifiedError(
                ErrorCode.LLM_API_ERROR,
                f"LLM 接口返回 {resp.status_code}：{detail}",
                suggestion="401/403 检查密钥；429 降频/换模型；5xx 可开启重试。",
                detail={"status": resp.status_code},
            )

    if client_factory is not None:
        client = client_factory()
    else:
        client = httpx.AsyncClient(timeout=timeout)

    async with client:
        if stream:
            async with client.stream("POST", url, json=body, headers=headers) as resp:
                _raise(resp)
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    chunk_raw = line[5:].strip()
                    if not chunk_raw:
                        continue
                    if chunk_raw == "[DONE]":
                        break
                    try:
                        _absorb(json.loads(chunk_raw))
                    except json.JSONDecodeError:
                        continue
        else:
            resp = await client.post(url, json=body, headers=headers)
            _raise(resp)
            _absorb(resp.json())

    return "".join(text_parts), usage, finish_reason


class LlmExecutor(NodeExecutor):
    node_type = "llm"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        # 1. 连接配置快速失败（错误码 LLM_CONFIG_ERROR）
        cfg = resolve_llm_config(
            provider=str(ctx.get("provider") or "custom"),
            model=str(ctx.get("model") or ""),
            api_base=str(ctx.get("api_base") or ""),
            api_key=str(ctx.get("api_key") or ""),
            node_id=ctx.node.id,
        )
        # 2. 解析提示词中的变量引用
        config = ctx.resolve_config(
            {
                "system_prompt": ctx.get("system_prompt") or "",
                "prompt": ctx.get("prompt") or "",
            }
        )
        system_prompt = str(config.get("system_prompt") or "")
        prompt = str(config.get("prompt") or "")
        if not system_prompt and not prompt:
            raise ValueError(f"LLM 节点 {ctx.node.id} 的提示词为空")

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if prompt:
            messages.append({"role": "user", "content": prompt})

        temperature = _num(ctx.get("temperature"), 0.7, 0.0, 2.0)
        max_tokens = ctx.get("max_tokens")
        timeout = _clamp_timeout(ctx.get("timeout"))
        want_stream = ctx.stream_enabled and ctx.get("stream", True) is not False

        text, usage, finish_reason = await chat_completion(
            cfg,
            messages,
            temperature=temperature,
            max_tokens=int(max_tokens) if max_tokens else None,
            timeout=timeout,
            stream=want_stream,
            emit_delta=ctx.emit_delta,
        )
        return NodeExecutionResult(
            outputs={
                "text": text,
                "model": cfg.model,
                "finish_reason": finish_reason or "",
                "usage": usage.to_dict(),
            },
            metadata={
                "inputs": {"system_prompt": system_prompt, "prompt": prompt},
                "model": cfg.model,
                "provider": cfg.provider,
                "stream": want_stream,
                "temperature": temperature,
            },
            usage=usage,
        )


def _env(key: str, _provider: str) -> str:
    return str(getattr(settings, key, "") or "")


def _num(raw: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(v, hi))


def _clamp_timeout(raw: Any) -> float:
    try:
        t = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    return max(1.0, min(t, _MAX_TIMEOUT))
