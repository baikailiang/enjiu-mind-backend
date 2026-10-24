"""阿里云百炼（DashScope SDK）调用封装的测试：地址判据、端点换算、流式收集。

覆盖「只要是阿里云的模型都走 SDK」这条约定：
- `is_dashscope_base` 认阿里云域下的所有地址形态（含 compatible-mode 兼容端点）；
- 登记成兼容端点时自动换算成 SDK 的 `.../api/v1`；
- 文本生成内部走流式（思考模式只支持流式），增量按需回调、用量取末块；
- 非阿里云地址不会被当成 SDK 端点。
"""
import pytest

import dashscope

from app.services import dashscope_client


class _Resp:
    """伪造一个 DashScope 响应（流式 chunk 与非流式响应结构相同）。"""

    def __init__(
        self,
        content=None,
        usage=None,
        status_code=200,
        code="",
        message="",
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.usage = usage
        if content is None:
            self.output = {"choices": []}
        else:
            self.output = {
                "choices": [{"message": {"role": "assistant", "content": content}}]
            }


def test_is_dashscope_base_matches_aliyun_addresses():
    """阿里云域下的地址都算（业务空间 / 公共云 / 国际站，两种端点形态都算）。"""
    assert dashscope_client.is_dashscope_base(
        "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com/api/v1"
    )
    assert dashscope_client.is_dashscope_base(
        "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    )
    assert dashscope_client.is_dashscope_base(
        "https://dashscope.aliyuncs.com/compatible-mode/v1"
    )
    assert dashscope_client.is_dashscope_base(
        "https://dashscope-intl.aliyuncs.com/api/v1"
    )
    # 非阿里云：别家厂商与本地部署都不算
    assert not dashscope_client.is_dashscope_base("https://open.bigmodel.cn/api/paas/v4")
    assert not dashscope_client.is_dashscope_base("https://api.deepseek.com/v1")
    assert not dashscope_client.is_dashscope_base("http://127.0.0.1:9997/v1")
    assert not dashscope_client.is_dashscope_base("")
    assert not dashscope_client.is_dashscope_base(None)


def test_dashscope_api_base_converts_compatible_endpoint():
    """兼容端点换算成 SDK 端点；已是 SDK 端点或其它地址原样返回。"""
    host = "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com"
    assert (
        dashscope_client._dashscope_api_base(f"{host}/compatible-mode/v1")
        == f"{host}/api/v1"
    )
    assert dashscope_client._dashscope_api_base(f"{host}/api/v1") == f"{host}/api/v1"
    # 末尾带斜杠也要认
    assert (
        dashscope_client._dashscope_api_base(
            "https://dashscope.aliyuncs.com/compatible-mode/v1/"
        )
        == "https://dashscope.aliyuncs.com/api/v1"
    )
    assert (
        dashscope_client._dashscope_api_base("http://127.0.0.1:9997/v1")
        == "http://127.0.0.1:9997/v1"
    )


def _patch_stream(monkeypatch, chunks):
    """把 SDK 的 Generation.call 换成返回预设 chunk 序列的假实现，记录入参与当时 base。"""
    calls: list[tuple[dict, str]] = []

    def fake_call(**kwargs):
        calls.append((dict(kwargs), dashscope.base_http_api_url))
        return iter(chunks)

    monkeypatch.setattr(dashscope.Generation, "call", staticmethod(fake_call))
    monkeypatch.setattr(
        dashscope, "base_http_api_url", "https://origin.example.com/api/v1"
    )
    return calls


def test_text_generation_collects_stream_and_reports_usage(monkeypatch):
    """兼容端点：换算成 /api/v1 后按流式调用，增量收成全文并按需回调。"""
    host = "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com"
    chunks = [
        _Resp(content="你好"),
        _Resp(content="，"),
        _Resp(content="世界"),
        # 末块没有正文，只有累计用量
        _Resp(content=None, usage={"input_tokens": 3, "output_tokens": 5}),
    ]
    calls = _patch_stream(monkeypatch, chunks)

    deltas: list[str] = []
    text, usage = dashscope_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="qwen3.8-max",
        api_key="sk-test",
        api_base=f"{host}/compatible-mode/v1",
        temperature=0.7,
        max_tokens=100,
        stream=True,
        emit_delta=deltas.append,
        extra_body={"enable_thinking": False, "thinking_budget": 4096},
    )

    assert text == "你好，世界"
    assert usage == {"input_tokens": 3, "output_tokens": 5}
    assert deltas == ["你好", "，", "世界"]

    kwargs, base_used = calls[0]
    # 登记的是兼容端点，实际请求打到 SDK 端点
    assert base_used == f"{host}/api/v1"
    assert kwargs["model"] == "qwen3.8-max"
    assert kwargs["messages"] == [{"role": "user", "content": "hi"}]
    assert kwargs["api_key"] == "sk-test"
    assert kwargs["temperature"] == 0.7
    assert kwargs["max_tokens"] == 100
    # 官方文档：思考模式只支持流式，统一按 message 格式增量输出
    assert kwargs["result_format"] == "message"
    assert kwargs["stream"] is True
    assert kwargs["incremental_output"] is True
    # 厂商特有生成参数原样透传（知识库「思考深度」走这里）
    assert kwargs["enable_thinking"] is False
    assert kwargs["thinking_budget"] == 4096
    # 调用结束要还回原来的全局地址，避免串台
    assert dashscope.base_http_api_url == "https://origin.example.com/api/v1"


def test_text_generation_does_not_emit_when_stream_not_requested(monkeypatch):
    """调用方没要流式：内部照样流式收全，但不回调任何增量。"""
    chunks = [_Resp(content="整段结果")]
    _patch_stream(monkeypatch, chunks)

    deltas: list[str] = []
    text, _usage = dashscope_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="qwen-plus",
        api_key="sk-test",
        api_base="https://dashscope.aliyuncs.com/api/v1",
        stream=False,
        emit_delta=deltas.append,
    )

    assert text == "整段结果"
    assert deltas == []


def test_text_generation_raises_on_error_chunk(monkeypatch):
    """流中某个 chunk 报错要立刻抛出，不能把半截结果当成功返回。"""
    chunks = [
        _Resp(content="半截"),
        _Resp(status_code=400, code="InvalidApiKey", message="Invalid API-key provided."),
    ]
    _patch_stream(monkeypatch, chunks)

    with pytest.raises(RuntimeError) as excinfo:
        dashscope_client.text_generation(
            [{"role": "user", "content": "hi"}],
            model="qwen-plus",
            api_key="bad",
            api_base="https://dashscope.aliyuncs.com/api/v1",
        )
    assert "InvalidApiKey" in str(excinfo.value)


def test_url_error_points_at_wrong_endpoint(monkeypatch):
    """网关被登记成 `/api/v1` 时，报错要说清「域名不是阿里云、该改成兼容地址」。

    SDK 原本只给一句 `InvalidParameter: url error, please check url`，既不提是
    按哪套协议发的，也不提地址该怎么改 —— 这是排查成本最高的一类失败。
    """
    chunks = [
        _Resp(
            status_code=400,
            code="InvalidParameter",
            message="url error, please check url",
        )
    ]
    _patch_stream(monkeypatch, chunks)

    with pytest.raises(RuntimeError) as excinfo:
        dashscope_client.text_generation(
            [{"role": "user", "content": "hi"}],
            model="gpt-4o-mini",
            api_key="sk-test",
            api_base="http://host:8000/api/v1",
        )

    message = str(excinfo.value)
    assert "url error" in message
    # 带上「当前怎么判的」和「该改成什么」
    assert "host/api/v1" in message
    assert "域名不是阿里云" in message
    assert "OpenAI 兼容" in message


def test_url_error_on_native_endpoint_names_the_protocol(monkeypatch):
    """阿里云地址自身报 url error（如业务空间 ID 写错）也要说明走的是哪套协议。"""
    chunks = [
        _Resp(
            status_code=400,
            code="InvalidParameter",
            message="url error, please check url",
        )
    ]
    _patch_stream(monkeypatch, chunks)

    with pytest.raises(RuntimeError) as excinfo:
        dashscope_client.text_generation(
            [{"role": "user", "content": "hi"}],
            model="qwen3.8-max",
            api_key="sk-test",
            api_base="https://llm-typo.cn-beijing.maas.aliyuncs.com/api/v1",
        )

    message = str(excinfo.value)
    assert "DashScope 原生协议" in message
    assert "llm-typo.cn-beijing.maas.aliyuncs.com/api/v1" in message


def test_non_url_error_is_not_annotated(monkeypatch):
    """鉴权 / 额度这类与协议无关的错，不要掺入地址判定的说明。"""
    chunks = [
        _Resp(
            status_code=400,
            code="InvalidApiKey",
            message="Invalid API-key provided.",
        )
    ]
    _patch_stream(monkeypatch, chunks)

    with pytest.raises(RuntimeError) as excinfo:
        dashscope_client.text_generation(
            [{"role": "user", "content": "hi"}],
            model="qwen-plus",
            api_key="bad",
            api_base="https://dashscope.aliyuncs.com/api/v1",
        )

    assert "本次按" not in str(excinfo.value)


def test_multimodal_describe_converts_base_and_sends_data_url(monkeypatch, tmp_path):
    """视觉：兼容端点同样换算成 /api/v1，帧以 data URL 传给 SDK。"""
    frame = tmp_path / "frame.png"
    frame.write_bytes(b"\x89PNG\r\n\x1a\n")

    calls: list[tuple[dict, str]] = []

    def fake_call(**kwargs):
        calls.append((dict(kwargs), dashscope.base_http_api_url))
        return _Resp(content=[{"text": "画面里是一间办公室"}])

    monkeypatch.setattr(
        dashscope.MultiModalConversation, "call", staticmethod(fake_call)
    )
    monkeypatch.setattr(
        dashscope, "base_http_api_url", "https://origin.example.com/api/v1"
    )

    host = "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com"
    text = dashscope_client.multimodal_describe(
        [frame],
        "描述这一帧",
        model="qwen3-vl-plus",
        api_key="sk-test",
        api_base=f"{host}/compatible-mode/v1",
        max_tokens=64,
    )

    assert text == "画面里是一间办公室"
    kwargs, base_used = calls[0]
    assert base_used == f"{host}/api/v1"
    content = kwargs["messages"][0]["content"]
    assert content[0] == {"text": "描述这一帧"}
    assert content[1]["image"].startswith("data:image/png;base64,")
    assert dashscope.base_http_api_url == "https://origin.example.com/api/v1"
