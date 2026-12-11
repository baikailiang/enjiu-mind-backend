"""
LLM 节点执行器 + 共享调用层。

密钥解析优先级：节点配置 api_key > 模型中心登记记录（仅「从模型中心选模型」的
LLM 节点带 model_type 字段，按 用途+厂商+模型名 严格匹配一条启用记录）> 环境变量
VLM_{PROVIDER}_API_KEY（与项目 vlm_client 同一套配置约定，本模块只读 settings，
不修改其值）。`resolve_llm_config` / `chat_completion` 供问题分类器、参数提取器
等节点复用（后两者不填 model_type、恒为空串，因此不走模型中心、沿用环境变量链路，
行为与老版本一致）。
"""
import asyncio
import json
import logging
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

import httpx

from app.core.config import settings
from app.core.workflow_engine import image_input
from app.services import dashscope_client, endpoint_router, volces_client, zhipu_client
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

log = logging.getLogger(__name__)


@dataclass
class TokenUsage:
    """一次 LLM 调用的 token 用量（工作流引擎移除后，这里是唯一出处）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }

_DEFAULT_TIMEOUT = 120.0
_MAX_TIMEOUT = 600.0

#: 温度上界。协议上的取值区间是 [0, 2)，**2.0 本身不合法**（阿里云百炼的
#: 兼容端点会直接 400："Temperature should be in [0.0, 2.0)"）。取 1.99
#: 作为「能稳定被所有厂商接受的最大值」，与 2.0 的采样差异可以忽略。
_MAX_TEMPERATURE = 1.99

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
            suggestion="在节点里选一个模型（模型中心已登记的模型可直接选），或配置环境变量 VLM_{}_MODEL。".format(
                provider.upper()
            ),
        )
    if not api_key:
        raise ClassifiedError(
            ErrorCode.LLM_CONFIG_ERROR,
            f"LLM 节点 {node_id or '(llm)'} 缺少 API Key：请在节点中填写，或配置环境变量 VLM_{provider.upper()}_API_KEY",
            suggestion=(
                "优先在「模型中心」为这个模型登记 API Key，再从节点里选择它；"
                f"或在节点上直接填 api_key，或配置环境变量 VLM_{provider.upper()}_API_KEY。"
            ),
        )
    if not api_base:
        raise ClassifiedError(
            ErrorCode.LLM_CONFIG_ERROR,
            f"LLM 节点 {node_id or '(llm)'} 无法确定 API 地址（provider={provider}，可配置节点 api_base）",
            suggestion=(
                "在节点上填 api_base（OpenAI 兼容地址，如 https://dashscope.aliyuncs.com/compatible-mode/v1），"
                "或在模型中心登记该模型的接口地址。"
            ),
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
        from sqlalchemy import select

        from app.db.session import SessionLocal
        from app.models.ai_model import AiModel
        from app.services import ai_model_service
    except Exception:  # noqa: BLE001 - 依赖缺失时与查无记录同样处理
        return None
    # 归属 + 平台授权条件：平台模型必须已授权给本租户才进入候选。tenant_id
    # 为 None 时只认平台级，并按记录级 enabled 兜底（无租户可校验授权）。
    scope = ai_model_service.tenant_model_scope(tenant_id)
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



#: 带图请求的 max_tokens 下限。实测（2026-10-20）qwen3.8-max 带图时 `max_tokens=32`
#: 会把预算全给思考过程：接口 200、正文空串、finish_reason=stop —— 最难排查的一种失败。
#: 有图时输入侧 token 本来就高，这个下限只是把「几乎必然空正文」的配置顶上去，
#: 执行器会同时打一条 warn 日志说明改动，不静默替用户改值。
_VISION_MIN_MAX_TOKENS = 512

#: 上游「我不认图」类报错的判别词。只在**这次请求确实带了图**时才看这些词，
#: 避免把纯文本调用的普通 400 误判成能力问题。
#:
#: **必须是否定式短语**（「不支持图片」而不是「图片」）。原先这里放的是裸的
#: "image" / "vision"，于是任何提到 image 的 400 都会命中——图片尺寸不符、
#: 格式不支持、URL 取不到、图片过大，全被说成 `MODEL_NO_VISION`，并建议用户
#: 「去模型中心换视觉模型」。真机实测（W23）8×8 小图返回
#: `The image length and width do not meet the model restrictions`，
#: 用户按建议换了模型依然失败：误导方向的代价远高于漏判。
#: 漏判的代价只是落到 `LLM_API_ERROR`（文案带上游原文，仍可排查）。
_NO_VISION_HINTS = (
    "not support image",
    "not support vision",
    "not support multimodal",
    "not support multi-modal",
    "does not support images",
    "unsupported image input",
    "no vision",
    "not a vision",
    "text-only",
    "text only",
    "不支持图片",
    "不支持图像",
    "不支持多模态",
    "不支持视觉",
)


def _looks_like_no_vision(detail: str) -> bool:
    low = (detail or "").lower()
    return any(hint in low for hint in _NO_VISION_HINTS)


#: 上游「图片尺寸不达标」类报错的判别词（W23 起真机见过两种表达）。
#: 单独成一类而不是并进 LLM_API_ERROR：用户要做的动作完全不同 ——
#: 换一张正常尺寸的图，而不是去查密钥、地址或者换模型。
_IMAGE_TOO_SMALL_HINTS = (
    "image length and width",
    "width and height",
    "larger than 10",
    "图片尺寸",
    "图片分辨率",
)


def _looks_like_image_too_small(detail: str) -> bool:
    low = (detail or "").lower()
    if any(hint in low for hint in _IMAGE_TOO_SMALL_HINTS):
        return True
    # 兜底：同时提到宽高与「必须更大 / 不满足限制」才算，避免把「图片过大」也吞进来
    return (
        ("height" in low and "width" in low)
        and any(word in low for word in ("larger", "greater", "at least", "restriction"))
        and not any(word in low for word in ("exceed", "too large", "maximum", "过大"))
    )


def _vision_cfg(cfg: LlmConfig) -> LlmConfig:
    """带图请求的接口地址改写：DashScope 原生端点 → 同域兼容端点。

    为什么必须改写：模型中心给「视觉理解」登记的是 SDK 原生端点
    （`.../api/v1`，导入侧识图走 `MultiModalConversation.call` 用的就是它），
    而本执行器只实现了 SDK 的**文本**方法 `Generation.call`，它不吃 content
    数组 —— 一加图就报 `InvalidParameter: url error`，错误信息把人误导到
    「地址填错了」上去。同一个模型换到 `.../compatible-mode/v1` 就正常返回，
    实测 `prompt_tokens_details.image_tokens=72`，图片确实进去了。

    只改带图请求，纯文本链路（原生端点 + SDK）一个字节都不动；也不改模型中心
    的登记值（那条记录同时服务于导入侧识图，改了会把那边弄坏）。
    """
    try:
        endpoint = endpoint_router.classify(cfg.api_base)
    except Exception:  # noqa: BLE001 - 判定失败就按原地址走，别把链路搞挂
        return cfg
    if endpoint.kind != endpoint_router.KIND_DASHSCOPE_NATIVE:
        return cfg
    base = endpoint.base
    if not base.endswith(endpoint_router.NATIVE_PATH):
        return cfg
    compat = base[: -len(endpoint_router.NATIVE_PATH)] + "/compatible-mode/v1"
    log.info(
        "LLM 带图请求：接口地址由 %s 改写为 %s（原生端点只实现了文本 SDK 调用）",
        cfg.api_base,
        compat,
    )
    return replace(cfg, api_base=compat)


def _reasoning_text(obj: dict[str, Any]) -> str:
    """把不同厂商的思考字段归一成一段文本。

    OpenAI 兼容端点常见三种写法：`reasoning_content`（DeepSeek/Qwen/vLLM）、
    `reasoning`（OpenRouter 等）、`thinking`；部分网关用 `reasoning_details`
    数组。都拿不到时返回空串。
    """
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    details = obj.get("reasoning_details")
    if isinstance(details, list):
        parts = []
        for item in details:
            if isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str) and text:
                    parts.append(text)
            elif isinstance(item, str) and item:
                parts.append(item)
        return "".join(parts)
    return ""


async def chat_completion(
    cfg: LlmConfig,
    messages: list[dict],
    *,
    temperature: float = 0.7,
    max_tokens: Optional[int] = None,
    timeout: float = _DEFAULT_TIMEOUT,
    stream: bool = False,
    emit_delta: Callable[[str], None] = lambda _t: None,
    emit_reasoning: Callable[[str], None] = lambda _t: None,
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

    归属只判一次（`endpoint_router.classify`）：阿里云的判定是「阿里云域名 +
    `/api/v1` 路径」两个条件，自建网关写成 `http://host:8000/api/v1` 不会再被
    误当成百炼。

    **带图请求**（`content` 是数组）：先按 `_vision_cfg` 把 DashScope 原生端点
    改写成同域兼容端点，再走下面的分支 —— 原生端点这条分支只实现了 SDK 的文本
    方法，喂 content 数组会报与真实原因无关的 `url error`。
    """
    has_images = image_input.message_has_images(messages)
    # 温度兜底钳制：这里是**所有**模型调用的唯一出口（LLM 节点、问题分类器、
    # 参数提取器都从这里走）。把 2.0 送上游必然 400，所以统一在出口挡住，
    # 免得每个执行器各写一遍、漏一个就复发（分类器原先自己 min(t, 2.0)）。
    temperature = _num(temperature, 0.7, 0.0, _MAX_TEMPERATURE)
    if has_images:
        cfg = _vision_cfg(cfg)
    ep = endpoint_router.classify(cfg.api_base)
    if ep.kind == endpoint_router.KIND_DASHSCOPE_NATIVE:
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

    if ep.kind == endpoint_router.KIND_ZHIPU:
        _kwargs = dict(
            model=cfg.model,
            api_key=cfg.api_key,
            api_base=cfg.api_base,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body=extra_body,
        )
        if stream:
            # 智谱走同步 SDK：直接在事件循环里遍历会阻塞 SSE 消费者，
            # 增量只能等生成结束才一起发出去。放到工作线程，并让增量回调
            # 切回事件循环，保证 RAG / 产物的队列能实时取到。
            loop = asyncio.get_running_loop()
            _text, _usage = await asyncio.to_thread(
                zhipu_client.text_generation,
                messages,
                stream=True,
                emit_delta=lambda delta: loop.call_soon_threadsafe(emit_delta, delta),
                **_kwargs,
            )
        else:
            _text, _usage = zhipu_client.text_generation(messages, **_kwargs)
        # 流式增量已在 SDK 侧逐段回调；非流式保持原来的「最后补一次全文」
        if _text and not stream:
            emit_delta(_text)
        _tu = TokenUsage()
        if _usage.get("prompt_tokens") is not None:
            _tu.prompt_tokens = int(_usage["prompt_tokens"])
        if _usage.get("completion_tokens") is not None:
            _tu.completion_tokens = int(_usage["completion_tokens"])
        return _text, _tu, None

    if ep.kind == endpoint_router.KIND_VOLCES:
        _kwargs = dict(
            model=cfg.model,
            api_key=cfg.api_key,
            api_base=cfg.api_base,
            temperature=temperature,
            max_tokens=max_tokens,
            extra_body=extra_body,
        )
        if stream:
            # Ark SDK 同样是同步调用：放工作线程遍历事件流，增量回调切回事件循环，
            # 避免阻塞正在消费 SSE 队列的协程。
            loop = asyncio.get_running_loop()
            _text, _usage = await asyncio.to_thread(
                volces_client.text_generation,
                messages,
                stream=True,
                emit_delta=lambda delta: loop.call_soon_threadsafe(emit_delta, delta),
                **_kwargs,
            )
        else:
            _text, _usage = volces_client.text_generation(messages, **_kwargs)
        # 流式增量已在 SDK 侧逐段回调；非流式保持原来的「最后补一次全文」
        if _text and not stream:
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
            # 推理型模型（qwen-max / o 系列 / deepseek 等）会先推一大段
            # reasoning_content，这段时间 content 恒为空。思考过程单独回调，
            # 与正文分流（不混进答案）。
            reasoning = _reasoning_text(delta_obj)
            if reasoning:
                reasoning_chars += len(reasoning)
                emit_reasoning(reasoning)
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

    async def _error_detail(resp: httpx.Response) -> str:
        """读 4xx/5xx 的响应体。

        **必须异步读**：流式分支的响应还没被消费，`resp.read()` 会抛
        `ResponseNotRead` 并落到 reason_phrase —— 用户只看到「400：Bad Request」，
        真正的原因（图片尺寸、参数非法、额度不足）全丢了。真机 W23 的
        1×1 图片 400 就是这么被吞成一句 Bad Request 的。
        """
        raw = b""
        aread = getattr(resp, "aread", None)
        if aread is not None:
            try:
                raw = await aread()
            except Exception:  # noqa: BLE001
                raw = b""
        if not raw:
            try:
                raw = resp.read()
            except Exception:  # noqa: BLE001
                raw = b""
        if not raw:
            return resp.reason_phrase
        text = raw.decode("utf-8", errors="replace")[:500]
        # 部分网关连错误也按 SSE 帧回（`data: {...}`），去掉前缀让原文能直接读
        if text.lstrip().startswith("data:"):
            text = text.lstrip()[5:].strip()
        return text

    async def _raise(resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            detail = await _error_detail(resp)
            if has_images and _looks_like_image_too_small(detail):
                # 带图 + 上游说尺寸不达标：不是密钥/地址问题，也不是模型不认图
                raise ClassifiedError(
                    ErrorCode.IMAGE_TOO_SMALL,
                    f"图片尺寸不符合模型要求（HTTP {resp.status_code}）：{detail}",
                    suggestion=(
                        "换一张正常尺寸的图片：长宽都要大于 10px（截图、相机照片都满足）。"
                        "1×1 这类占位图会被模型直接拒收。"
                    ),
                    detail={
                        "status": resp.status_code,
                        "model": cfg.model,
                        "provider": cfg.provider,
                    },
                )
            if has_images and _looks_like_no_vision(detail):
                # 带图 + 上游说「不认识 image/vision」= 选错模型，不是地址或密钥问题。
                # 单独归类，否则用户拿到 LLM_API_ERROR 只会去查配置
                raise ClassifiedError(
                    ErrorCode.MODEL_NO_VISION,
                    f"模型 {cfg.model} 不接受图片（HTTP {resp.status_code}）：{detail}",
                    suggestion=(
                        "到模型中心选一个「视觉理解」模型（如 qwen3.8-max / GLM-4V）；"
                        "或去掉节点里的图片，继续用当前这个深度思考模型。"
                    ),
                    detail={
                        "status": resp.status_code,
                        "model": cfg.model,
                        "provider": cfg.provider,
                    },
                )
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

    started = time.monotonic()
    try:
        async with client:
            if stream:
                async with client.stream("POST", url, json=body, headers=headers) as resp:
                    await _raise(resp)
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
                await _raise(resp)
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
    except httpx.TimeoutException as exc:
        # 模型推理超时单独归类（缺陷 D3）。旧版让 httpx.TimeoutException 一路冒到
        # classify 的 HTTP_TIMEOUT 分支，前端看到的是「HTTP 请求超时：」——冒号后面
        # 还是空的，用户会跑去排查 HTTP 节点/网络，而真正原因是模型生成没跑完。
        produced = sum(len(t) for t in text_parts)
        raise ClassifiedError(
            ErrorCode.LLM_TIMEOUT,
            f"模型 {cfg.model} 在 {timeout:g}s 内没有返回完整响应"
            + (f"（已输出 {produced} 字，剩余部分被截断）" if produced else ""),
            suggestion=(
                "在节点配置里调大「超时」（长文本/多字段提取建议 180s 以上）；"
                "同时调大「最大输出 token」，或减少字段数量、缩短字段描述；"
                "仍不够就把输入拆成多段分别提取。"
            ),
            detail={
                "model": cfg.model,
                "provider": cfg.provider,
                "timeout": timeout,
                "elapsed": round(time.monotonic() - started, 2),
                "partial_chars": produced,
            },
        ) from exc
    except httpx.ConnectError as exc:
        # 地址打不通（DNS 失败 / 端口没开 / 被防火墙拦）。旧行为是一路冒到
        # classify 的 HTTP_CONNECTION_ERROR 分支：文案「无法建立连接」**不带模型名**，
        # 且与 LLM_TIMEOUT 的专用化口径不一致，用户会被引去排查 HTTP 节点（真机 O4）。
        # 这一层拿得到 cfg，能给出模型名与 api_base，排错方向才是准的。
        raise ClassifiedError(
            ErrorCode.LLM_API_ERROR,
            f"模型服务地址不可达：{cfg.model} @ {cfg.api_base}（{exc or '连接失败'}）",
            suggestion=(
                "先确认 api_base 写对：应是厂商的 OpenAI 兼容根地址（形如 "
                "https://host/compatible-mode/v1），不要带 /chat/completions；"
                "再确认本机能访问该域名（代理/防火墙/VPN）。服务端代理开关见 "
                "LLM_TRUST_ENV：开着会把本机代理套到请求上，本地代理常把 SSE 缓冲掉。"
            ),
            detail={
                "model": cfg.model,
                "provider": cfg.provider,
                "api_base": cfg.api_base,
                "error_type": type(exc).__name__,
            },
        ) from exc
    except httpx.HTTPError as exc:
        # 其余传输层异常（代理握手失败、协议不支持、连接中途被掐断等）同样归到
        # LLM_API_ERROR：对 LLM 节点来说，「上游没正常应答」和「请求没发出去」
        # 是同一件事，都该带着模型名报出来。
        raise ClassifiedError(
            ErrorCode.LLM_API_ERROR,
            f"模型 {cfg.model} 请求失败（{type(exc).__name__}）：{exc or '无详细信息'}",
            suggestion=(
                "确认 api_base 协议/路径正确（需 https 或内网 http），代理可用；"
                "503/连接重置类问题可开启节点重试或调大超时。"
            ),
            detail={
                "model": cfg.model,
                "provider": cfg.provider,
                "api_base": cfg.api_base,
                "error_type": type(exc).__name__,
            },
        ) from exc

    if reasoning_chars:
        log.info("LLM 思考过程共 %d 字，正文 %d 字",
                 reasoning_chars, sum(len(t) for t in text_parts))
    text = "".join(text_parts)
    if has_images and not text.strip():
        # 实测：带图 + max_tokens 偏小时，思考过程会把预算吃光 —— 接口 200、
        # finish_reason=stop、正文空串。不主动报错的话，下游拿到空串照样跑下去，
        # 最终现象是「工作流跑通了但输出是空的」，比直接失败难查得多
        raise ClassifiedError(
            ErrorCode.LLM_EMPTY_RESPONSE,
            f"模型 {cfg.model} 带图返回了空正文（finish_reason={finish_reason or '未知'}）",
            suggestion=(
                "多半是思考过程把 max_tokens 用光了：调大「最大输出 token」（带图建议 512 以上）；"
                "如果仍然为空，说明这个模型不接受图片，换「视觉理解」模型再试。"
            ),
            detail={
                "model": cfg.model,
                "provider": cfg.provider,
                "finish_reason": finish_reason,
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
            },
            usage=usage,
        )
    return text, usage, finish_reason


def _env(key: str, _provider: str) -> str:
    return str(getattr(settings, key, "") or "")


def _num(raw: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(v, hi))


def _at_temperature_ceiling(raw: Any) -> bool:
    """用户是否把温度拉到了「协议上界或更高」（> = 2.0）。

    只用于决定要不要打 warn，不参与取值计算。
    """
    try:
        return float(raw) >= _MAX_TEMPERATURE + 1e-9
    except (TypeError, ValueError):
        return False


def _clamp_timeout(raw: Any) -> float:
    try:
        t = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    return max(1.0, min(t, _MAX_TIMEOUT))
