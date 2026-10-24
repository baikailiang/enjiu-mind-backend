"""
智谱（BigModel / ZhipuAI）对话与视觉模型封装：chat.completions。

跟阿里云百炼（dashscope_client）同一种接法：按模型地址路由到对应 SDK，作为
深度思考（llm）与视觉模型（vlm）两条调用链上的一个「厂商分支」。官方文档
《对话补全》给的端点本身是 OpenAI 兼容的：

    POST https://open.bigmodel.cn/api/paas/v4/chat/completions
    Authorization: Bearer <api_key>

智谱官方 SDK `zhipuai` 的 `ZhipuAI(api_key, base_url).chat.completions.create`
就是对这个端点的封装，且 `ZhipuAI` 构造支持 `base_url`，无需像 DashScope 那样
切全局地址。响应与 OpenAI 同构（choices[0].message.content / usage）。

- 文本（深度思考/对话）：`chat.completions` 传标准 messages 即可
- 视觉（GLM-4V 画面理解）：content 里混排 `{"type":"text"}` 与
  `{"type":"image_url","image_url":{"url": "data:...;base64,..."}}`

其他模块的使用方式（llm.py / vlm_client.py 已按此接线）：

    if zhipu_client.is_zhipu_base(cfg.api_base):
        text, usage = zhipu_client.text_generation(
            messages, model=..., api_key=..., api_base=...)
    ...
    if zhipu_client.is_zhipu_base(config.api_base):
        text = zhipu_client.multimodal_describe(
            frame_paths, prompt, model=..., api_key=..., api_base=...)
"""
import base64
import logging
from pathlib import Path
from typing import Callable, Optional

from app.services import endpoint_router

log = logging.getLogger(__name__)


def is_zhipu_base(api_base: Optional[str]) -> bool:
    """这段地址是不是智谱（BigModel）服务。

    智谱只有一套 OpenAI 兼容端点（open.bigmodel.cn/api/paas/v4），所以按域名
    判断即可；不是 bigmodel.cn 的地址不受影响。

    判据与阿里云 / 火山统一在 `endpoint_router.classify`：用 `urlsplit` 取
    hostname 做等值 / 后缀匹配，不用子串 —— 子串会把
    `http://gw.internal/open.bigmodel.cn/...` 这类路径也算成智谱。
    """
    return endpoint_router.classify(api_base).kind == endpoint_router.KIND_ZHIPU


def _client(api_key: str, api_base: str):
    try:
        from zhipuai import ZhipuAI  # 惰性导入：只在真走智谱端点时才拉起
    except ImportError as exc:
        raise RuntimeError("未安装 zhipuai SDK，无法调用智谱模型") from exc
    return ZhipuAI(api_key=api_key, base_url=api_base.rstrip("/"))


def _usage_dict(resp) -> dict:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return dict(usage)
    return {
        k: getattr(usage, k, None)
        for k in ("prompt_tokens", "completion_tokens", "total_tokens")
    }


def _collect_stream(
    resp, emit_delta: Optional[Callable[[str], None]]
) -> tuple[str, dict]:
    """把智谱 SDK 的流式 chunk 收成 (全文, usage)。

    chunk 与 OpenAI 同构：正文在 `choices[0].delta.content`；末块可能没有
    choices、只带累计 usage。增量按需回调，供「逐字显示」的调用方使用。
    """
    parts: list[str] = []
    usage: dict = {}
    for chunk in resp:
        # usage 通常只在末块出现，且可能与空 choices 一起返回
        chunk_usage = _usage_dict(chunk)
        if chunk_usage:
            usage = chunk_usage

        choices = getattr(chunk, "choices", None)
        if not choices:
            continue
        delta = getattr(choices[0], "delta", None)
        text = (getattr(delta, "content", "") or "") if delta is not None else ""
        if text:
            parts.append(text)
            if emit_delta is not None:
                emit_delta(text)
    return "".join(parts), usage


def text_generation(
    messages: list[dict],
    *,
    model: str,
    api_key: str,
    api_base: str,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    stream: bool = False,
    emit_delta: Optional[Callable[[str], None]] = None,
    extra_body: Optional[dict] = None,
) -> tuple[str, dict]:
    """文本生成（深度思考 / 对话）：返回 (text, usage)。

    默认非流式：一次性调用、一次性返回。`stream=True` 时遍历 SDK 的 chunk，
    逐段回调 `emit_delta`，同时仍返回拼好的全文 —— 两类调用方共用同一个入口，
    不需要各自判断厂商能力。

    messages 直接沿用 OpenAI 兼容的 `[{role, content}]`，智谱端点与 SDK 都认。

    extra_body 是厂商特有的生成控制参数，原样透传给 SDK 的
    `chat.completions.create(**kwargs)` —— 思考深度就走这里
    （`thinking` / `reasoning_effort`，见 thinking_params.thinking_body）。
    """
    kwargs: dict = {"model": model, "messages": messages, "stream": stream}
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens:
        kwargs["max_tokens"] = int(max_tokens)
    if extra_body:
        # 放最后合并：与其它厂商「extra_body 覆盖默认值」的语义保持一致
        kwargs.update(extra_body)
    resp = _client(api_key, api_base).chat.completions.create(**kwargs)

    if stream:
        return _collect_stream(resp, emit_delta)

    choices = getattr(resp, "choices", None)
    if not choices:
        raise RuntimeError("智谱对话补全没有返回 choices")
    message = getattr(choices[0], "message", None)
    text = (getattr(message, "content", "") or "") if message is not None else ""
    return text, _usage_dict(resp)


def multimodal_describe(
    frame_paths: list[Path],
    prompt: str,
    *,
    model: str,
    api_key: str,
    api_base: str,
    max_tokens: Optional[int] = None,
) -> str:
    """把若干本地帧交给视觉模型（GLM-4V），换回一段文字描述。

    与 vlm_client 的 OpenAI 兼容路径同一套 content 形态（text + image_url），
    智谱 SDK 对这套 messages 原生支持，图片用 base64 data URL。
    """
    content: list[dict] = [{"type": "text", "text": prompt}]
    for frame in frame_paths:
        data = frame.read_bytes()
        mime = "image/png" if frame.suffix.lower() == ".png" else "image/jpeg"
        content.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"},
            }
        )
    messages = [{"role": "user", "content": content}]
    kwargs: dict = {"model": model, "messages": messages, "stream": False}
    if max_tokens:
        kwargs["max_tokens"] = int(max_tokens)
    resp = _client(api_key, api_base).chat.completions.create(**kwargs)

    choices = getattr(resp, "choices", None)
    if not choices:
        raise RuntimeError("智谱多模态对话没有返回 choices")
    message = getattr(choices[0], "message", None)
    text = (getattr(message, "content", "") or "").strip() if message is not None else ""
    if not text:
        raise RuntimeError("智谱多模态对话返回了空描述")
    return text