"""
阿里云百炼（DashScope SDK）推理封装：深度思考（文本生成）与视觉模型（多模态）。

**只要是阿里云的模型，一律走本模块的 DashScope SDK**，不再落到 OpenAI 兼容的
`/chat/completions`。按官方文档《DashScope API 参考》（qwen-api-via-dashscope）
接入：SDK 的端点是 `{base}/api/v1`（业务空间专属形如
`https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api/v1`），而模型中心登记
百炼模型时存的是同一域名的 OpenAI 兼容模板（`.../compatible-mode/v1`）——
本模块在调用前自动换算（见 `_dashscope_api_base`），用户填哪种都落到 SDK 上。

SDK 用法：

- 纯文本（深度思考 / 对话）：`dashscope.Generation.call(model, messages, ...)`
- 多模态（视觉 / 画面理解）：`dashscope.MultiModalConversation.call(model, messages, ...)`

文本与多模态都按 `result_format=message` 解析（正文在
`output.choices[0].message.content`），并统一用 `stream=True` +
`incremental_output=True`：官方文档明确「Qwen3 商业版（思考模式）、Qwen3 开源版、
QwQ、QVQ 只支持流式输出」，统一流式对两类模型都成立；不需要逐字输出时由本模块
把增量收成整段返回（`stream` 参数只决定要不要回调 `emit_delta`）。

为什么单列一个模块：
- 与向量化（dashscope_embedding_client）共用同一套 DashScope SDK 与 base 形态
  判断，方便后续统一演进；
- SDK 的 `Generation.call` / `MultiModalConversation.call` 都不接收 `base_url`，
  工作空间专属地址只能通过临时切换全局 `dashscope.base_http_api_url` 生效——
  这里统一管理「切 + 还 + 加锁」，避免一次性改全局带来的并发串台。

其他模块的使用方式（llm.py / vlm_client.py / summary_service.py 已按此接线）：

    if dashscope_client.is_dashscope_base(cfg.api_base):
        text, usage = dashscope_client.text_generation(
            messages, model=cfg.model, api_key=cfg.api_key,
            api_base=cfg.api_base, temperature=..., max_tokens=...)
    ...
    if dashscope_client.is_dashscope_base(config.api_base):
        text = dashscope_client.multimodal_describe(
            frame_paths, prompt, model=..., api_key=...,
            api_base=config.api_base, max_tokens=settings.VLM_MAX_TOKENS)
"""
import base64
import logging
import threading
from pathlib import Path
from typing import Callable, Optional

from app.services import endpoint_router

log = logging.getLogger(__name__)

_lock = threading.Lock()


def is_dashscope_base(api_base: Optional[str]) -> bool:
    """这段地址是不是阿里云百炼（DashScope）的服务。

    百炼的地址都在 aliyuncs.com 域下：业务空间专属域名
    （`https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/...`，北京 / 新加坡等
    地域同理）与老的公共域名 `dashscope.aliyuncs.com` /
    `dashscope-intl.aliyuncs.com`。结尾是 `/api/v1`（SDK 原生端点）还是
    `/compatible-mode/v1`（OpenAI 兼容端点）都算 —— 阿里云一律走本模块的 SDK
    调用，兼容端点由 `_dashscope_api_base` 换算成 SDK 端点。

    判据在 `endpoint_router.classify`：**按域名等值 / 后缀匹配**，不再用子串
    （子串会把 `http://gw.internal/aliyuncs.com/api/v1` 这种也算成阿里云）。
    """
    return endpoint_router.classify(api_base).kind in (
        endpoint_router.KIND_DASHSCOPE_NATIVE,
        endpoint_router.KIND_DASHSCOPE_COMPAT,
    )


def is_dashscope_native_base(api_base: Optional[str]) -> bool:
    """是不是 DashScope **原生协议**端点（`.../api/v1`）。

    与 `is_dashscope_base` 的分工：
    - `is_dashscope_base` 回答「是不是阿里云」——向量 / 视觉链路用它，
      它们走 SDK 没问题（向量用 TextEmbedding、画面理解用
      MultiModalConversation，都是对的 SDK 方法）。
    - 本函数回答「该不该走 SDK 的文本生成」——只有原生端点才走。

    **为什么兼容端点不能换算成 /api/v1 走 SDK**：百炼的多模态模型
    （qwen3.8-max / qwen3.8-flash / qwen3.7-plus / qwen3-vl-* —— 本项目
    目录里可选的三个 LLM 恰好全是这类）用 `Generation.call` 调用会直接报
    `InvalidParameter: url error, please check url`，官方要求改用
    `MultiModalConversation.call`。而这些模型走 `/compatible-mode/v1`
    正是官方文档给出的用法。所以按地址判定协议，别按厂商判定。

    **判据是「阿里云域名 + /api/v1 路径」两个条件同时成立**（见
    `endpoint_router`）：只看路径会把 `http://host:8000/api/v1` 这类自建网关
    （vLLM / one-api / LiteLLM）误判成百炼，然后拿别人的域名去调 SDK，报一个
    与真实原因无关的 url error。
    """
    return endpoint_router.classify(api_base).kind == (
        endpoint_router.KIND_DASHSCOPE_NATIVE
    )


def _dashscope_api_base(api_base: str) -> str:
    """把登记地址换算成 DashScope SDK 的原生端点（`.../api/v1`）。

    逻辑已收到 `endpoint_router.dashscope_native_base`（向量 / 重排两个模块
    原先各有一份副本，一起合并）；这里保留函数名，便于测试与调用点沿用。
    """
    return endpoint_router.dashscope_native_base(api_base)


def _import_sdk():
    try:
        import dashscope  # 惰性导入：只在真走 DashScope 端点时才拉起
    except ImportError as exc:
        raise RuntimeError("未安装 dashscope SDK，无法调用阿里云百炼模型") from exc
    return dashscope


def _get(obj: object, key: str):
    """按名字取响应对象上的字段：SDK 的响应对象属性与字典两种访问都支持。"""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


def _endpoint_hint(api_base: Optional[str]) -> str:
    """给「url error」补一句能照着改的说明。

    SDK 报的 `InvalidParameter: url error` 只说明「这个 URL 我不认」，完全不提
    「为什么会按这套协议调」。加上地址判定的结果，才能区分两种完全不同的成因：
    登记的是百炼地址但路径/域名写错，还是本来就是自建网关被登记成了 `/api/v1`。
    """
    ep = endpoint_router.classify(api_base)
    if ep.looks_like_dashscope_native_path:
        return (
            f"当前地址 {ep.describe()} 的路径形如 DashScope 原生端点，但域名不是"
            "阿里云。自建 / 第三方网关（vLLM、one-api、LiteLLM、FastGPT 等）"
            "应登记它的 OpenAI 兼容地址（通常以 /v1 结尾，如 http://host:8000/v1）"
        )
    return (
        f"本次按「{ep.label}」调用（{ep.describe()}）。"
        "百炼请使用 *.aliyuncs.com 域名下的 /api/v1；自建网关请使用其 "
        "OpenAI 兼容地址（通常以 /v1 结尾）"
    )


def _check(resp, action: str, api_base: Optional[str] = None) -> None:
    if getattr(resp, "status_code", None) != 200:
        code = getattr(resp, "code", "")
        message = str(getattr(resp, "message", "") or "")
        # 只在报错文案本身提到 url 时追加提示：额度、鉴权、内容审核这些错
        # 与协议判定无关，掺进去反而干扰排查
        if api_base is not None and "url" in message.lower():
            message = f"{message}（{_endpoint_hint(api_base)}）"
        raise RuntimeError(f"DashScope {action}失败（code={code}）：{message}")


def _usage_dict(resp) -> dict:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return {}
    if hasattr(usage, "to_dict"):
        try:
            return dict(usage.to_dict())
        except Exception:  # noqa: BLE001 - 解析失败当没有用量信息，不阻断主流程
            return {}
    if isinstance(usage, dict):
        return dict(usage)
    return {}


def _message_text(resp) -> str:
    """取出这一段回复的正文。

    `result_format=message` 时正文在 `output.choices[0].message.content`：
    纯文本模型是字符串，视觉 / 音频系列是 `[{"text": ...}]` 的分段列表。
    老格式（`result_format=text`）的 `output.text` 作为兜底。
    """
    output = _get(resp, "output")
    choices = _get(output, "choices")
    if isinstance(choices, (list, tuple)) and choices:
        message = _get(choices[0], "message")
        content = _get(message, "content")
        if isinstance(content, list):
            return "".join(
                str(item.get("text", ""))
                for item in content
                if isinstance(item, dict) and item.get("text")
            )
        if content is not None:
            return str(content)
    return str(_get(output, "text") or "")


def _collect_stream(
    resp,
    emit_delta: Optional[Callable[[str], None]],
    action: str,
    api_base: Optional[str] = None,
) -> tuple[str, dict]:
    """把 SDK 的流式响应收成 (全文, usage)。

    stream=True 时 SDK 返回一个可迭代的响应对象，每个 chunk 的结构与非流式
    响应一致（status_code / output / usage）。逐块校验状态码并累积正文；
    用量取最后一个带 usage 的 chunk（DashScope 在末尾的 chunk 里给累计值）。
    `emit_delta` 非空时逐块回调，供「逐字显示」的调用方使用。

    `api_base` 只用于出错时补一句协议归属说明（见 `_endpoint_hint`）。
    """
    parts: list[str] = []
    usage: dict = {}
    if resp is None or not hasattr(resp, "__iter__"):
        # 兜底：SDK 没按流式返回（正常不会发生）时按单次响应处理，
        # 免得抛「object is not iterable」这种看不出原因的错
        _check(resp, action, api_base)
        text = _message_text(resp)
        if text and emit_delta is not None:
            emit_delta(text)
        return text, _usage_dict(resp)
    for chunk in resp:
        _check(chunk, action, api_base)
        text = _message_text(chunk)
        if text:
            parts.append(text)
            if emit_delta is not None:
                emit_delta(text)
        chunk_usage = _usage_dict(chunk)
        if chunk_usage:
            usage = chunk_usage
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
    """纯文本生成（深度思考 / 对话）：返回 (正文, usage)。

    messages 沿用 OpenAI 兼容的 `[{role, content}]` 结构，DashScope SDK 直接认。
    **只接管原生端点**（`.../api/v1`，判据见 `is_dashscope_native_base`）；
    兼容端点（`.../compatible-mode/v1`）由调用方走 OpenAI 兼容流程。

    内部一律用流式（`stream=True` + `incremental_output=True`）：官方文档明确
    「Qwen3 商业版（思考模式）、Qwen3 开源版、QwQ、QVQ 只支持流式输出」，统一
    流式对两类模型都成立。`stream` 参数只决定要不要把增量逐段回调给 `emit_delta`
    （工作流节点做逐字显示用）；不需要时静默收成整段返回，对调用方等价于一次性请求。

    extra_body 是厂商特有的生成控制参数（`enable_thinking` / `thinking_budget`
    这类，见 thinking_params.thinking_body），按 SDK 的生成参数原样透传。
    """
    dashscope = _import_sdk()
    params: dict = {
        "result_format": "message",
        "stream": True,
        "incremental_output": True,
    }
    if extra_body:
        # 厂商特有的生成参数放最后合并：与 OpenAI 兼容路径 body.update(extra_body)
        # 同一套语义，避免被上面的默认值覆盖
        params.update(extra_body)
    with _lock:  # 切换全局 base 期间互斥，避免并发调用串到对方的地址
        old = dashscope.base_http_api_url
        try:
            if api_base:
                dashscope.base_http_api_url = _dashscope_api_base(api_base)
            resp = dashscope.Generation.call(
                model=model,
                messages=messages,
                api_key=api_key,
                temperature=temperature,
                max_tokens=max_tokens,
                **params,
            )
            return _collect_stream(
                resp, emit_delta if stream else None, "文本生成", api_base
            )
        finally:
            dashscope.base_http_api_url = old


def multimodal_describe(
    frame_paths: list[Path],
    prompt: str,
    *,
    model: str,
    api_key: str,
    api_base: str,
    max_tokens: Optional[int] = None,
) -> str:
    """把若干本地帧交给多模态模型，换回一段文字描述（画面理解）。

    与 vlm_client 的 OpenAI 兼容路径对应：那边 content 用 `image_url` 传 base64
    图；DashScope 原生则是 content 里用 `{"image": "data:...;base64,..."}` 传
    `data_url`——SDK 自动附带 mime，无需再拼 image_url 层。阿里云的地址（含
    `.../compatible-mode/v1`）都由这里接管，调用前换算成 SDK 的 `.../api/v1`。
    """
    dashscope = _import_sdk()
    content: list[dict] = [{"text": prompt}]
    for frame in frame_paths:
        data = frame.read_bytes()
        mime = "image/png" if frame.suffix.lower() == ".png" else "image/jpeg"
        content.append(
            {"image": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}
        )
    messages = [{"role": "user", "content": content}]

    with _lock:
        old = dashscope.base_http_api_url
        try:
            if api_base:
                dashscope.base_http_api_url = _dashscope_api_base(api_base)
            resp = dashscope.MultiModalConversation.call(
                model=model,
                messages=messages,
                api_key=api_key,
                max_tokens=max_tokens,
                stream=False,
            )
        finally:
            dashscope.base_http_api_url = old
    _check(resp, "多模态画面理解", api_base)

    output = _get(resp, "output")
    if not _get(output, "choices"):
        raise RuntimeError("DashScope 多模态画面理解没有返回 choices")
    # 解析口径与文本生成统一（见 _message_text）：content 可能是字符串，
    # 也可能是 `[{"text": ...}]` 的分段列表
    text = _message_text(resp).strip()
    if not text:
        raise RuntimeError("DashScope 多模态画面理解返回了空内容")
    return text