"""
LLM 节点执行器 + 共享调用层。

密钥解析优先级：节点配置 api_key > 模型中心登记记录（仅「从模型中心选模型」的
LLM 节点带 model_type 字段，按 用途+厂商+模型名 严格匹配一条启用记录）> 环境变量
VLM_{PROVIDER}_API_KEY（与项目 vlm_client 同一套配置约定，本模块只读 settings，
不修改其值）。`resolve_llm_config` / `chat_completion` 供问题分类器、参数提取器
等节点复用（后两者不填 model_type、恒为空串，因此不走模型中心、沿用环境变量链路，
行为与老版本一致）。
"""
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from app.core.config import settings
from app.services import dashscope_client, volces_client, zhipu_client
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
    TokenUsage,
)

log = logging.getLogger(__name__)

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
    # 腾讯混元：走 TokenHub（MaaS 统一网关）的 OpenAI 兼容端点，鉴权用 Bearer API Key，
    # 请求/响应结构与 OpenAI 一致，所以和上面几家共用同一条通用链路
    "hunyuan": "https://tokenhub.tencentmaas.com/v1",
    # MiniMax：官方同时提供 Anthropic 兼容与 OpenAI 兼容两套协议，这里走 OpenAI 兼容
    # （POST {base}/chat/completions，Authorization: Bearer <MINIMAX_API_KEY>）。
    # 地址与 vlm_client.VENDORS 里的厂商级配置保持一致（国内站；国际站 api.minimax.io/v1）
    "minimax": "https://api.minimaxi.com/v1",
    # 百度千帆 v2 版推理接口兼容 OpenAI 规范：对话端点是
    # POST https://qianfan.baidubce.com/v2/chat/completions，鉴权用千帆 API Key
    # （Authorization: Bearer <API Key>），请求体与响应体结构与 OpenAI 一致，
    # 所以走下面同一条通用链路，不需要单独的 SDK 分支
    "baidu": "https://qianfan.baidubce.com/v2",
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
    model_type: str = "",
    node_id: str = "",
    tenant_id: Optional[int] = None,
) -> LlmConfig:
    """解析 LLM 连接配置并快速失败（错误码 LLM_CONFIG_ERROR）。

    api_base / api_key 各自独立解析，优先级一致：节点显式配置 > 模型中心登记
    记录（仅当调用方传入 model_type，即「从模型中心选模型」的 LLM 节点）>
    环境变量 > 厂商默认地址。分类器 / 提取器不填 model_type（恒为空串），
    走环境变量链路。
    """
    provider = str(provider or "custom").strip().lower()
    model = str(model or "").strip() or _env(f"VLM_{provider.upper()}_MODEL", provider)
    api_base = str(api_base or "").strip()
    api_key = str(api_key or "").strip()

    # 模型中心：用户是在模型中心把 API Key / 接口地址填进去的（见
    # ai_model_service.resolve_registered_model 的说明），从中心选模型的节点
    # 执行时就该用那份配置。严格按「用途 + 厂商 + 模型名」匹配一条启用记录，
    # 匹配不上就回落环境变量，不做模糊兜底 —— 拿别家厂商的密钥调别家的端点，
    # 只会产出更难懂的报错。
    if model_type and (not api_key or not api_base):
        center = _center_model_config(
            provider, model, model_type.strip().lower(), tenant_id
        )
        if center:
            api_base = api_base or center[0]
            api_key = api_key or center[1]

    api_base = (
        api_base
        or _env(f"VLM_{provider.upper()}_API_BASE", provider)
        or VENDOR_DEFAULT_BASES.get(provider, "")
    )
    api_key = api_key or _env(f"VLM_{provider.upper()}_API_KEY", provider)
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


def _center_model_config(
    provider: str, model: str, model_type: str, tenant_id: Optional[int] = None
) -> Optional[tuple[str, str]]:
    """从模型中心（ai_models 表）按「用途 + 厂商 + 模型名」严格匹配一条启用记录。

    返回 (api_base, api_key)；查无记录 / 数据库不可用一律返回 None，由调用方
    回落到环境变量兜底。DB 依赖惰性导入，保持本模块与引擎其余部分一样轻
    （与 knowledge.py 执行器里的 SessionLocal 用法同一套约定）。

    **归属**：只看本租户的 + 平台级共享的。`tenant_id` 为 None 时只认平台级 ——
    这里查不到会回落环境变量，代价只是「没接上模型中心」，而查错了的代价是
    拿别的组织登记的密钥去调别人的端点，两害相权取其轻。
    """
    try:
        from sqlalchemy import or_, select

        from app.db.session import SessionLocal
        from app.models.ai_model import PLATFORM_TENANT_ID, AiModel
    except Exception:  # noqa: BLE001 - 依赖缺失时与查无记录同样处理
        return None
    scope = (
        AiModel.tenant_id == PLATFORM_TENANT_ID
        if tenant_id is None
        else or_(
            AiModel.tenant_id == int(tenant_id),
            AiModel.tenant_id == PLATFORM_TENANT_ID,
        )
    )
    try:
        with SessionLocal() as db:  # type: ignore[call-arg]
            record = db.scalar(
                select(AiModel).where(
                    AiModel.model_type == model_type,
                    AiModel.vendor == provider,
                    AiModel.model_name == model,
                    AiModel.enabled.is_(True),
                    scope,
                )
            )
    except Exception:  # noqa: BLE001 - 查询失败回落环境变量，不打断执行链路
        return None
    if record is None or not str(getattr(record, "api_key", "") or "").strip():
        return None
    return str(record.api_base or ""), str(record.api_key)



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
    extra_body: Optional[dict[str, Any]] = None,
) -> tuple[str, TokenUsage, Optional[str]]:
    """调用 OpenAI 兼容 chat/completions。返回 (text, usage, finish_reason)。

    非默认传输（测试）可通过 client_factory 注入。

    **阿里云按协议分流，不按厂商**：只有 DashScope 原生端点（`.../api/v1`）
    才走 SDK（Generation.call）；登记成 `.../compatible-mode/v1` 的走下面的
    OpenAI 兼容流程。

    这一条是踩坑踩出来的：百炼的多模态模型（qwen3.8-max / qwen3.8-flash /
    qwen3.7-plus / qwen3-vl-*，也就是本项目目录里可选的那三个 LLM）用
    Generation.call 调会直接报 `InvalidParameter: url error, please check url`，
    官方要求改用 MultiModalConversation.call。而这些模型走兼容端点正是官方
    文档给的用法 —— 与其维护一张「哪些模型是多模态」的能力表，不如按地址
    判定协议：地址写的是哪套协议，就用哪套。

    智谱端点（open.bigmodel.cn）走智谱 SDK（chat.completions.create）；
    火山端点（ark.cn-beijing.volces.com）走 Ark SDK（responses.create）。
    其余 OpenAI 兼容端点保持走下面的 chat/completions 流程。
    """
    if dashscope_client.is_dashscope_native_base(cfg.api_base):
        _text, _usage = dashscope_client.text_generation(
            messages,
            model=cfg.model,
            api_key=cfg.api_key,
            api_base=cfg.api_base,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=stream,
            emit_delta=emit_delta if stream else None,
            extra_body=extra_body,
        )
        # 流式时增量已在 SDK 侧逐块回调过；非流式时在这里补一次全文，
        # 与下面 OpenAI 兼容路径 _absorb 的收尾行为保持一致（不重复发）
        if _text and not stream:
            emit_delta(_text)
        _tu = TokenUsage()
        # DashScope 用量键名是 input/output/total_tokens，与 OpenAI 不同
        if _usage.get("input_tokens") is not None:
            _tu.prompt_tokens = int(_usage["input_tokens"])
        if _usage.get("output_tokens") is not None:
            _tu.completion_tokens = int(_usage["output_tokens"])
        return _text, _tu, None

    if zhipu_client.is_zhipu_base(cfg.api_base):
        _text, _usage = zhipu_client.text_generation(
            messages,
            model=cfg.model,
            api_key=cfg.api_key,
            api_base=cfg.api_base,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body=extra_body,
        )
        if _text:
            emit_delta(_text)
        _tu = TokenUsage()
        if _usage.get("prompt_tokens") is not None:
            _tu.prompt_tokens = int(_usage["prompt_tokens"])
        if _usage.get("completion_tokens") is not None:
            _tu.completion_tokens = int(_usage["completion_tokens"])
        return _text, _tu, None

    if volces_client.is_volces_base(cfg.api_base):
        _text, _usage = volces_client.text_generation(
            messages,
            model=cfg.model,
            api_key=cfg.api_key,
            api_base=cfg.api_base,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body=extra_body,
        )
        if _text:
            emit_delta(_text)
        _tu = TokenUsage()
        # Ark responses 用量键名是 input/output_tokens，与 OpenAI 不同
        if _usage.get("input_tokens") is not None:
            _tu.prompt_tokens = int(_usage["input_tokens"])
        if _usage.get("output_tokens") is not None:
            _tu.completion_tokens = int(_usage["output_tokens"])
        return _text, _tu, None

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
    if extra_body:
        # 厂商特有的生成控制参数（如阿里云的 enable_thinking / thinking_budget）
        # 直接并进请求体：OpenAI 兼容端点不认的键会被忽略，不会因此报错。
        # 放在最后合并，避免被上面的默认值覆盖。
        body.update(extra_body)

    url = cfg.api_base.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"}

    text_parts: list[str] = []
    usage = TokenUsage()
    finish_reason: Optional[str] = None
    reasoning_chars = 0
    logged_reasoning = False

    def _absorb(chunk: dict[str, Any]) -> None:
        nonlocal finish_reason, reasoning_chars, logged_reasoning
        # 部分网关会推 `data: []` / `data: null` 这类非对象负载；不是对象就跳过，
        # 否则下面的 .get 会抛 AttributeError，把可读的接口错误变成 INTERNAL_ERROR
        if not isinstance(chunk, dict):
            return
        choices = chunk.get("choices") or []
        delta = ""
        if choices:
            delta_obj = choices[0].get("delta") or choices[0].get("message") or {}
            delta = delta_obj.get("content") or ""
            # 推理型模型（qwen-max / o 系列等）会先推一大段 reasoning_content，
            # 这段时间 content 恒为空。**不透传**（思考过程不是产物正文），
            # 但必须记下来 —— 否则现象就是「点了生成，前端一直转圈，日志一行没有」，
            # 完全看不出是模型在思考而不是链路卡死。
            reasoning = delta_obj.get("reasoning_content") or ""
            if reasoning:
                reasoning_chars += len(reasoning)
                if not logged_reasoning:
                    logged_reasoning = True
                    log.info(
                        "LLM 正在输出思考过程（reasoning_content），正文要等思考结束才开始"
                    )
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
        # trust_env 决定要不要沿用系统代理。默认 False：本地代理会缓冲 SSE，
        # 流式接口会一个字都收不到（见 settings.LLM_TRUST_ENV 的说明）。
        client = httpx.AsyncClient(
            timeout=timeout, trust_env=settings.LLM_TRUST_ENV
        )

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
            # 2xx 也可能不是 JSON（网关/反代的 HTML 错误页、代理拦截页）。原来直接
            # resp.json()，JSONDecodeError 会一路冒到 classify 变成 INTERNAL_ERROR，
            # 用户看不到「上游返回了非 JSON」这个真正原因，也无法据此排错。
            try:
                payload = resp.json()
            except ValueError as exc:
                raise ClassifiedError(
                    ErrorCode.LLM_API_ERROR,
                    f"LLM 接口返回的不是 JSON（HTTP {resp.status_code}）：{resp.text[:200]}",
                    suggestion=(
                        "确认 api_base 指向 OpenAI 兼容的 /chat/completions 端点"
                        "（不少网关出错时返回 HTML 错误页或空响应）。"
                    ),
                    detail={"status": resp.status_code, "body_preview": resp.text[:500]},
                ) from exc
            if not isinstance(payload, dict):
                raise ClassifiedError(
                    ErrorCode.LLM_API_ERROR,
                    f"LLM 接口返回的 JSON 不是对象：{type(payload).__name__}",
                    suggestion="确认 api_base 是 OpenAI 兼容端点；本平台按 chat/completions 的响应结构解析。",
                    detail={"status": resp.status_code},
                )
            _absorb(payload)

    if reasoning_chars:
        log.info("LLM 思考过程共 %d 字，正文 %d 字",
                 reasoning_chars, sum(len(t) for t in text_parts))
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
            model_type=str(ctx.get("model_type") or ""),
            node_id=ctx.node.id,
            tenant_id=ctx.tenant_id,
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
            raise ClassifiedError(
                ErrorCode.LLM_CONFIG_ERROR,
                f"LLM 节点 {ctx.node.id} 的提示词为空",
                suggestion="请在节点中填写 system_prompt 或 prompt（支持变量引用）。",
            )

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if prompt:
            messages.append({"role": "user", "content": prompt})

        temperature = _num(ctx.get("temperature"), 0.7, 0.0, 2.0)
        max_tokens = ctx.get("max_tokens")
        timeout = _clamp_timeout(ctx.get("timeout"))
        want_stream = ctx.stream_enabled and ctx.get("stream", True) is not False

        # 「输出给最终用户」：生成过程中的增量同时推给 answer 通道（给最终用户看的流）。
        #
        # 为什么只有 LLM 节点能做到**真**流式：answer / end 节点都在上游跑完之后才执行，
        # 手里只有完整文本，只能切块「假装」逐字（首字延迟 = 整个生成时间）。只有这里
        # 拿得到模型真实的 token 流，所以首字延迟就是模型的第一个 token。
        #
        # 注意：下面各条厂商链路（通用 OpenAI 兼容 / dashscope / zhipu / volces）在
        # **非流式**时也会拿完整文本调一次 emit_delta，所以这里不需要再补一次兜底 ——
        # 关掉「流式输出」只是变成「一次性推完整文本」。
        reply_to_user = ctx.get("reply_to_user") is True

        def _emit_delta(text_chunk: str) -> None:
            ctx.emit_delta(text_chunk)  # 画布节点卡片（调试用）
            if reply_to_user:
                # emit_event 由引擎补上 run_id / node_id，多个 LLM 节点时调用方可据此区分
                ctx.emit_event("answer", {"chunk": text_chunk})

        text, usage, finish_reason = await chat_completion(
            cfg,
            messages,
            temperature=temperature,
            max_tokens=int(max_tokens) if max_tokens else None,
            timeout=timeout,
            stream=want_stream,
            emit_delta=_emit_delta,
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
                "reply_to_user": reply_to_user,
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
