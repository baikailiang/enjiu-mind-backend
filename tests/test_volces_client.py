"""火山方舟（Ark Responses API）：非流式一次性返回，流式逐事件回调增量。"""
import asyncio
import time
from types import SimpleNamespace

import pytest

from app.core.workflow_engine.executors import llm as wf_llm
from app.services import volces_client

_BASE = "https://ark.cn-beijing.volces.com/api/v3"


def _usage(prompt: int = 3, completion: int = 5) -> dict:
    return {
        "input_tokens": prompt,
        "output_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _non_stream_resp(text: str = "整段答案", usage: dict | None = None):
    return SimpleNamespace(
        output=[
            SimpleNamespace(
                type="message",
                content=[SimpleNamespace(type="output_text", text=text)],
            )
        ],
        usage=usage or _usage(),
    )


def _delta(text: str):
    return SimpleNamespace(type="response.output_text.delta", delta=text)


def _completed(usage: dict | None = None):
    return SimpleNamespace(
        type="response.completed",
        response=SimpleNamespace(usage=usage or _usage()),
    )


class _Stream:
    def __init__(self, events):
        self._events = events
        self.closed = False

    def __iter__(self):
        return iter(self._events)

    def close(self):
        self.closed = True


def _patch_create(monkeypatch, resp):
    calls: list[dict] = []

    class _Responses:
        def create(self, **kwargs):
            calls.append(kwargs)
            return resp

    class _Client:
        responses = _Responses()

    monkeypatch.setattr(volces_client, "_client", lambda api_key, api_base: _Client())
    return calls


def test_text_generation_non_stream_keeps_single_response(monkeypatch):
    """默认路径不变：一次调用、一次返回，不回调任何增量。"""
    calls = _patch_create(monkeypatch, _non_stream_resp())
    deltas: list[str] = []

    text, usage = volces_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="doubao-seed-2-1-pro",
        api_key="ark-test",
        api_base=_BASE,
        temperature=0.7,
        max_tokens=100,
        emit_delta=deltas.append,
    )

    assert text == "整段答案"
    assert usage == _usage()
    assert deltas == []
    assert calls[0]["stream"] is False
    assert calls[0]["max_output_tokens"] == 100
    assert "max_tokens" not in calls[0]
    assert calls[0]["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    ]


def test_text_generation_stream_collects_deltas_and_usage(monkeypatch):
    """流式路径：逐块回调、拼成全文，usage 取 completed 事件。"""
    stream = _Stream([_delta("你好"), _delta("，"), _delta("世界"), _completed(_usage(2, 4))])
    calls = _patch_create(monkeypatch, stream)
    deltas: list[str] = []

    text, usage = volces_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="doubao-seed-2-1-pro",
        api_key="ark-test",
        api_base=_BASE,
        stream=True,
        emit_delta=deltas.append,
        extra_body={"thinking": {"type": "enabled"}},
    )

    assert text == "你好，世界"
    assert deltas == ["你好", "，", "世界"]
    assert usage == _usage(2, 4)
    assert stream.closed is True
    assert calls[0]["stream"] is True
    assert calls[0]["thinking"] == {"type": "enabled"}


def test_text_generation_stream_ignores_unrelated_events(monkeypatch):
    """推理/创建等非正文事件不能中断收集，也不能当正文回调。"""
    stream = _Stream(
        [
            SimpleNamespace(type="response.created", response=SimpleNamespace()),
            SimpleNamespace(type="response.reasoning_text.delta", delta="思考"),
            _delta("正文"),
            _completed(_usage(1, 1)),
        ]
    )
    _patch_create(monkeypatch, stream)
    deltas: list[str] = []

    text, usage = volces_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="doubao-seed-2-1-pro",
        api_key="ark-test",
        api_base=_BASE,
        stream=True,
        emit_delta=deltas.append,
    )

    assert text == "正文"
    assert deltas == ["正文"]
    assert usage == _usage(1, 1)


def test_text_generation_stream_incomplete_returns_partial_text(monkeypatch):
    """incomplete 是正常终止（如触顶 max_output_tokens），保留已生成内容与用量。"""
    stream = _Stream(
        [
            _delta("前半段"),
            SimpleNamespace(
                type="response.incomplete",
                response=SimpleNamespace(usage=_usage(2, 6)),
            ),
        ]
    )
    _patch_create(monkeypatch, stream)
    deltas: list[str] = []

    text, usage = volces_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="doubao-seed-2-1-pro",
        api_key="ark-test",
        api_base=_BASE,
        stream=True,
        emit_delta=deltas.append,
    )

    assert text == "前半段"
    assert deltas == ["前半段"]
    assert usage == _usage(2, 6)


def test_text_generation_stream_failed_event_raises(monkeypatch):
    """response.failed 要抛出可读错误，并关闭流。"""
    stream = _Stream(
        [
            _delta("开头"),
            SimpleNamespace(
                type="response.failed",
                response=SimpleNamespace(
                    error=SimpleNamespace(code="InvalidParameter", message="模型不可用")
                ),
            ),
        ]
    )
    _patch_create(monkeypatch, stream)

    with pytest.raises(RuntimeError, match="模型不可用"):
        volces_client.text_generation(
            [{"role": "user", "content": "hi"}],
            model="doubao-seed-2-1-pro",
            api_key="ark-test",
            api_base=_BASE,
            stream=True,
        )
    assert stream.closed is True


def test_text_generation_stream_error_event_raises(monkeypatch):
    stream = _Stream([SimpleNamespace(type="error", message="限流，请稍后重试")])
    _patch_create(monkeypatch, stream)

    with pytest.raises(RuntimeError, match="限流"):
        volces_client.text_generation(
            [{"role": "user", "content": "hi"}],
            model="doubao-seed-2-1-pro",
            api_key="ark-test",
            api_base=_BASE,
            stream=True,
        )


def test_chat_completion_streams_before_model_finishes(monkeypatch):
    """同步 SDK 必须放到工作线程：首块要在调用返回前送达队列。"""

    def fake_text_generation(messages, **kwargs):
        assert kwargs["stream"] is True
        kwargs["emit_delta"]("第一段")
        time.sleep(0.05)
        kwargs["emit_delta"]("第二段")
        return "第一段第二段", _usage(2, 4)

    monkeypatch.setattr(wf_llm.volces_client, "text_generation", fake_text_generation)

    async def _run():
        queue: asyncio.Queue[str] = asyncio.Queue()

        def emit(delta: str) -> None:
            queue.put_nowait(delta)

        task = asyncio.create_task(
            wf_llm.chat_completion(
                wf_llm.LlmConfig("doubao", "doubao-seed-2-1-pro", _BASE, "ark-test"),
                [{"role": "user", "content": "hi"}],
                stream=True,
                emit_delta=emit,
            )
        )
        first = await asyncio.wait_for(queue.get(), timeout=1)
        assert not task.done()  # 模型还在生成，但首块已经到了
        text, usage, finish_reason = await task
        second = await asyncio.wait_for(queue.get(), timeout=1)
        return first, second, text, usage, finish_reason

    first, second, text, usage, finish_reason = asyncio.run(_run())

    assert first == "第一段"
    assert second == "第二段"
    assert text == "第一段第二段"
    assert usage.prompt_tokens == 2
    assert usage.completion_tokens == 4
    assert finish_reason is None


def test_chat_completion_non_stream_emits_full_text_once(monkeypatch):
    """非流式火山调用保持原行为：客户端不回调，引擎在末尾整段发一次。"""

    def fake_text_generation(messages, **kwargs):
        assert "stream" not in kwargs
        return "整段答案", _usage()

    monkeypatch.setattr(wf_llm.volces_client, "text_generation", fake_text_generation)
    deltas: list[str] = []

    text, usage, finish_reason = asyncio.run(
        wf_llm.chat_completion(
            wf_llm.LlmConfig("doubao", "doubao-seed-2-1-pro", _BASE, "ark-test"),
            [{"role": "user", "content": "hi"}],
            stream=False,
            emit_delta=deltas.append,
        )
    )

    assert text == "整段答案"
    assert deltas == ["整段答案"]
    assert usage.prompt_tokens == 3
    assert usage.completion_tokens == 5
    assert finish_reason is None


def test_response_msg_maps_chat_parts_to_responses_types():
    """带图请求：chat 的 `image_url` 必须映射成 Responses 的 `input_image`。

    原样透传时 Responses 侧会把这一项当未知类型 —— 图片被静默丢掉，回答看着
    正常但少了一半信息（工作流里最难查的一类）。
    """
    msg = volces_client._response_msg(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "图里是什么"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA", "detail": "high"},
                },
            ],
        }
    )
    assert msg["content"] == [
        {"type": "input_text", "text": "图里是什么"},
        {
            "type": "input_image",
            "image_url": "data:image/png;base64,AAAA",
            "detail": "high",
        },
    ]


def test_response_msg_keeps_plain_text_unchanged():
    """纯文本行为不变：仍然包成一段 input_text。"""
    assert volces_client._response_msg({"role": "system", "content": "你是助手"}) == {
        "role": "system",
        "content": [{"type": "input_text", "text": "你是助手"}],
    }
