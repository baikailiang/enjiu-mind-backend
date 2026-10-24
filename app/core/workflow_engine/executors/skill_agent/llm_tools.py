"""OpenAI 兼容端点的 function calling 调用（技能包 Agent 专用）。

为什么不用 `executors/llm.py::chat_completion`：那是全平台所有文本链路的唯一出口
（LLM 节点 / 分类器 / 提取器 / 摘要 / 问题路由……）。给它加 `tools` 参数会把
「工具调用」这种结构性变化带进纯文本链路，任何一个厂商分支漏处理都会炸在
已经被验证过的节点上。所以这里单独实现一条只服务 Agent 的请求，错误仍然统一
抛 `ClassifiedError`，由 `errors.classify` 归类。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import TokenUsage
from app.core.workflow_engine.executors.llm import LlmConfig

#: 单次模型调用的默认超时；真实值由循环按剩余预算钳制
DEFAULT_CALL_TIMEOUT = 90.0


@dataclass
class ToolCall:
    """模型发起的一次工具调用（arguments 保留原始 JSON 字符串，解析失败可回灌）。"""

    id: str
    name: str
    arguments: str = ""

    def parsed_arguments(self) -> tuple[dict[str, Any], Optional[str]]:
        """解析参数；失败返回 (空 dict, 错误说明)。"""
        raw = (self.arguments or "").strip()
        if not raw:
            return {}, None
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            return {}, f"工具参数不是合法 JSON：{exc}"
        if not isinstance(value, dict):
            return {}, "工具参数必须是 JSON 对象"
        return value, None


@dataclass
class ToolTurn:
    """一轮模型回复：要么给正文，要么给工具调用（也可能两者都有）。"""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: Optional[str] = None
    usage: TokenUsage = field(default_factory=TokenUsage)


def _content_text(message: dict[str, Any]) -> str:
    """`content` 兼容字符串与分段数组两种形态（部分兼容网关会回数组）。"""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _parse_usage(payload: Any) -> TokenUsage:
    usage = TokenUsage()
    if not isinstance(payload, dict):
        return usage
    if payload.get("prompt_tokens") is not None:
        usage.prompt_tokens = int(payload["prompt_tokens"] or 0)
    if payload.get("completion_tokens") is not None:
        usage.completion_tokens = int(payload["completion_tokens"] or 0)
    elif payload.get("total_tokens") is not None:
        usage.completion_tokens = max(
            0, int(payload["total_tokens"] or 0) - usage.prompt_tokens
        )
    return usage


def _raise_api_error(resp: httpx.Response, cfg: LlmConfig) -> None:
    try:
        detail = resp.read().decode("utf-8", errors="replace")[:500]
    except Exception:  # noqa: BLE001
        detail = resp.reason_phrase
    text = (detail or "").lower()
    if resp.status_code in (400, 404, 422) and (
        "tool" in text or "function" in text or "tools" in text
    ):
        # 端点不认 tools 字段：这既可能是模型不支持，也可能是地址指到了原生协议。
        # 单独给一条能直接照做的建议，别让人去查 Key 和网络。
        raise ClassifiedError(
            ErrorCode.SKILL_AGENT_UNSUPPORTED_PROTOCOL,
            f"模型 {cfg.model} 的端点不支持工具调用（HTTP {resp.status_code}）：{detail}",
            suggestion=(
                "换一个支持 function calling 的模型（OpenAI 兼容端点），"
                "或把接口地址改成 DashScope 的 .../compatible-mode/v1。"
            ),
            detail={"status": resp.status_code, "api_base": cfg.api_base},
        )
    raise ClassifiedError(
        ErrorCode.LLM_API_ERROR,
        f"模型 {cfg.model} 返回 HTTP {resp.status_code}：{detail}",
        suggestion=(
            "401/403：检查 API Key；429：降低频率或换模型；"
            "5xx：上游模型服务异常，可开启节点重试。"
        ),
        detail={"status": resp.status_code, "api_base": cfg.api_base},
    )


async def chat_with_tools(
    cfg: LlmConfig,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    temperature: float = 0.2,
    max_tokens: Optional[int] = None,
    timeout: float = DEFAULT_CALL_TIMEOUT,
    tool_choice: str = "auto",
) -> ToolTurn:
    """调一次 chat/completions，返回正文与工具调用。"""
    if not tools:
        # 没有工具时 tool_choice 会 400；直接省略
        tool_choice = "auto"
    body: dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    if max_tokens:
        body["max_tokens"] = int(max_tokens)
    if tools:
        body["tools"] = tools
        body["tool_choice"] = tool_choice
    url = cfg.api_base.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"}

    # trust_env 与 llm.chat_completion 同口径：默认不吃系统代理，避免本地代理
    # 缓冲/改写 SSE 与长响应（见 settings.LLM_TRUST_ENV 的说明）。
    try:
        async with httpx.AsyncClient(
            timeout=timeout, trust_env=settings.LLM_TRUST_ENV
        ) as client:
            resp = await client.post(url, json=body, headers=headers)
            if resp.status_code >= 400:
                _raise_api_error(resp, cfg)
            try:
                payload = resp.json()
            except ValueError as exc:
                raise ClassifiedError(
                    ErrorCode.LLM_API_ERROR,
                    f"模型 {cfg.model} 返回的不是 JSON（HTTP {resp.status_code}）：{resp.text[:200]}",
                    suggestion="确认 api_base 指向 OpenAI 兼容的 /chat/completions 端点。",
                    detail={"status": resp.status_code},
                ) from exc
    except ClassifiedError:
        raise
    except httpx.TimeoutException as exc:
        produced = sum(len(m.get("content") or "") for m in messages if isinstance(m, dict))
        raise ClassifiedError(
            ErrorCode.LLM_TIMEOUT,
            f"模型 {cfg.model} 在 {timeout:g}s 内没有返回（上下文约 {produced} 字）",
            suggestion="增大节点超时，或减少最大轮次、缩短技能说明/技能输入。",
            detail={"model": cfg.model, "timeout": timeout},
        ) from exc
    except httpx.HTTPError as exc:
        raise ClassifiedError(
            ErrorCode.LLM_API_ERROR,
            f"模型服务请求失败（{type(exc).__name__}）：{exc}",
            suggestion="确认 api_base 可访问、协议与路径正确，并检查本机网络与代理。",
            detail={"api_base": cfg.api_base},
        ) from exc

    if not isinstance(payload, dict):
        raise ClassifiedError(
            ErrorCode.LLM_API_ERROR,
            f"模型 {cfg.model} 返回的 JSON 不是对象：{type(payload).__name__}",
            suggestion="确认 api_base 是 OpenAI 兼容端点；本链路按 chat/completions 的响应结构解析。",
        )
    choices = payload.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        raise ClassifiedError(
            ErrorCode.LLM_API_ERROR,
            f"模型 {cfg.model} 的响应里没有 choices",
            suggestion="检查上游网关是否改写了响应结构；可先用同一模型在 LLM 节点里试跑确认。",
            detail={"keys": sorted(payload.keys())[:12]},
        )
    choice = choices[0]
    message = choice.get("message") or {}
    raw_calls = message.get("tool_calls") or []
    calls: list[ToolCall] = []
    if isinstance(raw_calls, list):
        for index, item in enumerate(raw_calls):
            if not isinstance(item, dict):
                continue
            function = item.get("function") or {}
            if not isinstance(function, dict):
                continue
            name = str(function.get("name") or "").strip()
            if not name:
                continue
            arguments = function.get("arguments")
            if isinstance(arguments, (dict, list)):
                arguments = json.dumps(arguments, ensure_ascii=False)
            calls.append(
                ToolCall(
                    id=str(item.get("id") or f"call_{index}"),
                    name=name,
                    arguments=str(arguments or ""),
                )
            )
    return ToolTurn(
        content=_content_text(message),
        tool_calls=calls,
        finish_reason=choice.get("finish_reason"),
        usage=_parse_usage(payload.get("usage")),
    )
