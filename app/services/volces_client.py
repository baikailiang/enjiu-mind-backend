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
文本在 `resp.output_text`。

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
from typing import Optional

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


def _response_msg(message: dict) -> dict:
    """把 OpenAI 调用的消息结构转成 Responses API 的 content 列表结构。

    文本内容统一包成 `[{"type": "input_text", "text": ...}]`；已是列表形态的
    原样保留（个别调用方可能直接给多模态列表）。
    """
    role = str(message.get("role") or "user")
    content = message.get("content")
    if isinstance(content, list):
        parts = content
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


def text_generation(
    messages: list[dict],
    *,
    model: str,
    api_key: str,
    api_base: str,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    extra_body: Optional[dict] = None,
) -> tuple[str, dict]:
    """文本生成（深度思考 / 对话）：一次非流式 Responses 调用，返回 (text, usage)。

    messages 沿用 OpenAI 兼容的 `[{role, content}]`，内部转成 Responses 结构。

    extra_body 是厂商特有的生成控制参数，原样透传给 `responses.create(**kwargs)` ——
    思考开关就走这里（`thinking.type`，见 thinking_params.thinking_body）。
    """
    kwargs: dict = {
        "model": model,
        "input": [_response_msg(m) for m in messages],
        "stream": False,
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens:
        kwargs["max_tokens"] = int(max_tokens)
    if extra_body:
        # 放最后合并：与其它厂商「extra_body 覆盖默认值」的语义保持一致
        kwargs.update(extra_body)
    resp = _client(api_key, api_base).responses.create(**kwargs)
    return (getattr(resp, "output_text", "") or ""), _usage_dict(resp)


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