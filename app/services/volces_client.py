"""
火山引擎（Volcengine Ark）对话与视觉模型封装：responses API。

与阿里云（dashscope_client）、智谱（zhipu_client）同一套接法：按模型地址路由
到对应厂商 SDK，作为深度思考（llm）与视觉模型（vlm）两条调用链上的一个分支。

与本项目已接入的火山向量模型（volces_embedding_client）的分工：
- 共同点：都用 `volcenginesdkarkruntime.Ark`，地址判断共享 `is_volces_base`
  （这便是「一套逻辑」的部分——`ark.cn-beijing.volces.com` 的归属判定只有一份）；
- 差异：向量走 `client.multimodal_embeddings.create`，推理走
  `client.responses.create`，且推理的 content 是 `input_text` / `input_image`，
  与 OpenAI 兼容的 `chat.completions` 结构不同——所以 client 的构造与请求参数
  各自保留，不强行强行合并。

官方调用形态（Responses API）：
    client = Ark(base_url="https://ark.cn-beijing.volces.com/api/v3", api_key=api_key)
    resp = client.responses.create(
        model="doubao-seed-evolving",
        input=[{"role": "user", "content": [
            {"type": "input_image", "image_url": "https://..."},
            {"type": "input_text", "text": "你看见了什么？"},
        ]}],
    )
文本在 `resp.output` 的 message 项里（`content[].text`），流式则从
`response.output_text.delta` 事件逐块取 `event.delta`。

其他模块的接线方式（llm.py / vlm_client.py 已按此使用）：

    if volces_client.is_volces_base(cfg.api_base):
        text, usage = volces_client.text_generation(
            messages, model=..., api_key=..., api_base=..., temperature=...)
    ...
    if volces_client.is_volces_base(config.api_base):
        text = volces_client.multimodal_describe(
            frame_paths, prompt, model=..., api_key=..., api_base=...)
"""
import base64
import logging
from pathlib import Path
from typing import Callable, Optional

from app.services.volces_embedding_client import is_volces_base

log = logging.getLogger(__name__)


def _client(api_key: str, api_base: str):
    try:
        from volcenginesdkarkruntime import Ark  # 惰性导入：大 SDK，用时才拉起
    except ImportError as exc:
        raise RuntimeError(
            "未安装火山引擎 Ark SDK（volcengine-python-sdk[ark]），无法调用火山模型"
        ) from exc
    return Ark(api_key=api_key.strip(), base_url=api_base.strip().rstrip("/"))


def _response_part(part) -> dict:
    """把 chat 协议的分段转成 Responses 协议的分段。

    两套协议的**图片类型名不一样**：chat 是 `image_url`（值形如
    `{"url": "..."}`），Responses 是 `input_image`（值直接是 URL 字符串）。
    原样透传的话，Responses 侧会把这一项当成未知类型 —— 轻则图片被静默丢弃
    （回答凭空少了一半信息），重则直接参数错。文本同理：`text` → `input_text`。
    """
    if not isinstance(part, dict):
        return {"type": "input_text", "text": str(part or "")}
    kind = part.get("type")
    if kind == "image_url":
        raw_url = part.get("image_url")
        detail = None
        if isinstance(raw_url, dict):
            detail = raw_url.get("detail")
            raw_url = raw_url.get("url")
        image: dict = {"type": "input_image", "image_url": str(raw_url or "")}
        # detail 仅在显式给出时透传（auto 是默认值，传了反而可能被个别网关拒）
        if detail in ("low", "high"):
            image["detail"] = detail
        return image
    if kind == "text":
        return {"type": "input_text", "text": str(part.get("text") or "")}
    return part


def _response_msg(message: dict) -> dict:
    """把 OpenAI 调用的消息结构转成 Responses API 的 content 列表结构。

    纯文本统一包成 `[{"type": "input_text", "text": ...}]`；已是列表形态的逐项
    转成 Responses 的类型名（见 `_response_part`）。转完仍是不认识的类型就原样保留，
    让上游自己报错 —— 比在这里猜一个类型更好排查。
    """
    role = str(message.get("role") or "user")
    content = message.get("content")
    if isinstance(content, list):
        parts = [_response_part(part) for part in content]
    else:
        parts = [{"type": "input_text", "text": str(content or "")}]
    return {"role": role, "content": parts}


def _usage_dict(resp) -> dict:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return dict(usage)
    return {
        k: getattr(usage, k, None)
        for k in ("input_tokens", "output_tokens", "total_tokens")
    }


def _output_text(resp) -> str:
    """从 Responses 返回体里拼出 assistant 文本（SDK 的 Response 无 output_text 属性）。"""
    parts: list[str] = []
    for item in getattr(resp, "output", None) or []:
        if getattr(item, "type", None) != "message":
            continue
        for content in getattr(item, "content", None) or []:
            if getattr(content, "type", None) == "output_text":
                parts.append(getattr(content, "text", "") or "")
    return "".join(parts)


def _error_message(error) -> str:
    if isinstance(error, dict):
        return str(error.get("message") or "")
    return str(getattr(error, "message", "") or "")


def _collect_stream(
    resp, emit_delta: Optional[Callable[[str], None]]
) -> tuple[str, dict]:
    """遍历 Responses 流式事件：文本增量逐块回调，用量取终止事件的 response.usage。"""
    parts: list[str] = []
    usage: dict = {}
    try:
        for event in resp:
            event_type = getattr(event, "type", "")
            if event_type == "response.output_text.delta":
                delta = getattr(event, "delta", "") or ""
                if delta:
                    parts.append(delta)
                    if emit_delta is not None:
                        emit_delta(delta)
            elif event_type in ("response.completed", "response.incomplete"):
                usage = _usage_dict(getattr(event, "response", None)) or usage
            elif event_type == "response.failed":
                error = getattr(getattr(event, "response", None), "error", None)
                raise RuntimeError(_error_message(error) or "火山模型生成失败")
            elif event_type == "error":
                raise RuntimeError(
                    getattr(event, "message", "") or "火山模型流式返回错误"
                )
    finally:
        resp.close()
    return "".join(parts), usage


def text_generation(
    messages: list[dict],
    *,
    model: str,
    api_key: str,
    api_base: str,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    extra_body: Optional[dict] = None,
    stream: bool = False,
    emit_delta: Optional[Callable[[str], None]] = None,
) -> tuple[str, dict]:
    """文本生成（深度思考 / 对话）：返回 (text, usage)。

    默认一次非流式 Responses 调用；`stream=True` 时逐块回调 `emit_delta`，
    返回值仍是拼好的全文与用量，调用方无需区分两种模式的收尾。

    messages 沿用 OpenAI 兼容的 `[{role, content}]`，内部转成 Responses 结构。

    extra_body 是厂商特有的生成控制参数，原样透传给 `responses.create(**kwargs)` ——
    思考开关就走这里（`thinking.type`，见 thinking_params.thinking_body）。
    """
    kwargs: dict = {
        "model": model,
        "input": [_response_msg(m) for m in messages],
        "stream": stream,
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens:
        # Ark Responses API 的字段名是 max_output_tokens（不是 chat 的 max_tokens）
        kwargs["max_output_tokens"] = int(max_tokens)
    if extra_body:
        # 放最后合并：与其它厂商「extra_body 覆盖默认值」的语义保持一致
        kwargs.update(extra_body)
    resp = _client(api_key, api_base).responses.create(**kwargs)
    if stream:
        return _collect_stream(resp, emit_delta)
    return _output_text(resp), _usage_dict(resp)


def multimodal_describe(
    frame_paths: list[Path],
    prompt: str,
    *,
    model: str,
    api_key: str,
    api_base: str,
    max_tokens: Optional[int] = None,
) -> str:
    """把若干本地帧交给多模态模型（视觉），换回一段文字描述。

    按官方 `input_image` 结构传图；本地帧走 base64 data URL，与其余厂商一致。
    """
    content: list[dict] = [{"type": "input_text", "text": prompt}]
    for frame in frame_paths:
        data = frame.read_bytes()
        mime = "image/png" if frame.suffix.lower() == ".png" else "image/jpeg"
        content.append(
            {"type": "input_image",
             "image_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}
        )
    input_msgs = [{"role": "user", "content": content}]
    kwargs: dict = {"model": model, "input": input_msgs, "stream": False}
    if max_tokens:
        kwargs["max_tokens"] = int(max_tokens)
    resp = _client(api_key, api_base).responses.create(**kwargs)
    text = (getattr(resp, "output_text", "") or "").strip()
    if not text:
        raise RuntimeError("火山多模态对话返回了空描述")
    return text