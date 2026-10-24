"""智谱（BigModel / ZhipuAI）文本调用：非流式保持一次性返回，流式逐块回调。"""
import asyncio
import time
from types import SimpleNamespace

from app.core.workflow_engine.executors import llm as wf_llm
from app.services import zhipu_client


def _usage(prompt: int = 3, completion: int = 5) -> dict:
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _non_stream_resp(content: str = "整段答案", usage: dict | None = None):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=usage or _usage(),
    )


def _chunk(content: str | None = None, usage: dict | None = None):
    choices = (
        [SimpleNamespace(delta=SimpleNamespace(content=content))]
        if content is not None
        else []
    )
    return SimpleNamespace(choices=choices, usage=usage)


def _patch_create(monkeypatch, resp):
    calls: list[dict] = []

    class _Completions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return resp

    class _Chat:
        completions = _Completions()

    class _Client:
        chat = _Chat()

    monkeypatch.setattr(zhipu_client, "_client", lambda api_key, api_base: _Client())
    return calls


def test_text_generation_non_stream_keeps_single_response(monkeypatch):
    """默认路径不变：一次调用、一次返回，不回调任何增量。"""
    calls = _patch_create(monkeypatch, _non_stream_resp())
    deltas: list[str] = []

    text, usage = zhipu_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="glm-4",
        api_key="sk-test",
        api_base="https://open.bigmodel.cn/api/paas/v4",
        temperature=0.7,
        max_tokens=100,
        emit_delta=deltas.append,
    )

    assert text == "整段答案"
    assert usage == _usage()
    assert deltas == []
    assert calls[0]["stream"] is False
    assert calls[0]["messages"] == [{"role": "user", "content": "hi"}]
    assert calls[0]["temperature"] == 0.7
    assert calls[0]["max_tokens"] == 100


def test_text_generation_stream_collects_deltas_and_usage(monkeypatch):
    """流式路径：逐块回调、拼成全文，usage 取最后一个带用量的 chunk。"""
    chunks = [
        _chunk("你好"),
        _chunk("，"),
        _chunk("世界"),
        _chunk(None, usage=_usage(2, 4)),
    ]
    calls = _patch_create(monkeypatch, iter(chunks))
    deltas: list[str] = []

    text, usage = zhipu_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="glm-4-plus",
        api_key="sk-test",
        api_base="https://open.bigmodel.cn/api/paas/v4",
        stream=True,
        emit_delta=deltas.append,
        extra_body={"thinking": {"type": "enabled"}},
    )

    assert text == "你好，世界"
    assert deltas == ["你好", "，", "世界"]
    assert usage == _usage(2, 4)
    assert calls[0]["stream"] is True
    assert calls[0]["thinking"] == {"type": "enabled"}


def test_text_generation_stream_tolerates_empty_choices_and_delta(monkeypatch):
    """空 choices（只带 usage）与 delta 为空的块不能中断收集。"""
    chunks = [
        SimpleNamespace(choices=[], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=None)], usage=None),
        _chunk("正文"),
        _chunk(None, usage=_usage(1, 1)),
    ]
    _patch_create(monkeypatch, iter(chunks))
    deltas: list[str] = []

    text, usage = zhipu_client.text_generation(
        [{"role": "user", "content": "hi"}],
        model="glm-4",
        api_key="sk-test",
        api_base="https://open.bigmodel.cn/api/paas/v4",
        stream=True,
        emit_delta=deltas.append,
    )

    assert text == "正文"
    assert deltas == ["正文"]
    assert usage == _usage(1, 1)


def test_chat_completion_streams_before_model_finishes(monkeypatch):
    """同步 SDK 必须放到工作线程：首块要在调用返回前送达队列。"""

    def fake_text_generation(messages, **kwargs):
        assert kwargs["stream"] is True
        kwargs["emit_delta"]("第一段")
        time.sleep(0.05)
        kwargs["emit_delta"]("第二段")
        return "第一段第二段", _usage(2, 4)

    monkeypatch.setattr(wf_llm.zhipu_client, "text_generation", fake_text_generation)

    async def _run():
        queue: asyncio.Queue[str] = asyncio.Queue()

        def emit(delta: str) -> None:
            queue.put_nowait(delta)

        task = asyncio.create_task(
            wf_llm.chat_completion(
                wf_llm.LlmConfig(
                    "zhipu", "glm-4", "https://open.bigmodel.cn/api/paas/v4", "sk-test"
                ),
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
    """非流式智谱调用保持原行为：客户端不回调，引擎在末尾整段发一次。"""

    def fake_text_generation(messages, **kwargs):
        assert "stream" not in kwargs
        return "整段答案", _usage()

    monkeypatch.setattr(wf_llm.zhipu_client, "text_generation", fake_text_generation)
    deltas: list[str] = []

    text, usage, finish_reason = asyncio.run(
        wf_llm.chat_completion(
            wf_llm.LlmConfig(
                "zhipu", "glm-4", "https://open.bigmodel.cn/api/paas/v4", "sk-test"
            ),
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
