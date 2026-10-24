"""LLM 节点 2026-10-21 真机测试所暴露 4 个缺陷的回归用例。

都是「诊断信息质量」类问题，不修也不影响跑通，但会把人引向错误的排障方向：

1. **token 明细不落库**（W1B）：`NodeState.to_payload()` 只抛 total，
   持久层拿不到 prompt/completion，成本看板只能看总数；
2. **超时归因降级**（W7）：外层 `asyncio.wait_for` 与执行器读同一个
   `data.timeout`，外层必先触发，`LLM_TIMEOUT`（带模型名/秒数/建议）成死代码；
3. **图片错误误判**（W23）：判别词含裸 "image"，尺寸/格式类 400 全被说成
   「模型不认图」，建议用户换模型 —— 换了也没用；
4. **温度上界越界**（W5B）：协议上是 `[0, 2)` 半开区间，填满 2.0 必被上游 400；
5. **地址不可达归类**（O4）：模型服务连不上被报成 `HTTP_CONNECTION_ERROR`
   （「无法建立连接」，不带模型名），与 `LLM_TIMEOUT` 的专用化口径不一致。

用这几条钉住行为，避免以后改动时悄悄退化。
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.core.workflow_engine.dsl import NodeSpec
from app.core.workflow_engine.engine import (
    COMPLETED,
    TIMEOUT_GRACE_SECONDS,
    NodeState,
    engine_wait_timeout,
)
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode, classify
from app.core.workflow_engine.executors.llm import (
    _MAX_TEMPERATURE,
    LlmConfig,
    _looks_like_no_vision,
    chat_completion,
)


def _node(node_type: str, **data) -> NodeSpec:
    return NodeSpec(id="n1", type=node_type, title="t", position={"x": 0, "y": 0}, data=data)


# ── W1B：token 明细 ───────────────────────────────────────────────────────


def test_node_payload_carries_prompt_and_completion_tokens():
    s = NodeState("llm_1", "llm", "LLM")
    s.status = COMPLETED
    s.usage_prompt = 74
    s.usage_completion = 50
    s.usage_total = 124

    payload = s.to_payload()

    assert payload["prompt_tokens"] == 74
    assert payload["completion_tokens"] == 50
    assert payload["total_tokens"] == 124


# ── W7：超时归因 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("node_type", ["llm", "parameter_extractor", "question_classifier"])
def test_wait_timeout_gives_model_backed_nodes_a_grace(node_type):
    """自己发模型请求的节点：外层 wait_for 要晚于内层 httpx 超时，才能抛 LLM_TIMEOUT。"""
    assert engine_wait_timeout(_node(node_type, timeout=1), 1.0) == 1.0 + TIMEOUT_GRACE_SECONDS


@pytest.mark.parametrize("node_type", ["code", "http_request", "template"])
def test_wait_timeout_leaves_other_nodes_untouched(node_type):
    """其余节点只有外层 wait_for 这一道超时，加缓冲等于偷偷放宽它们的上限。"""
    assert engine_wait_timeout(_node(node_type, timeout=1), 1.0) == 1.0


# ── W23：图片错误归类 ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "detail",
    [
        # 真机 W23 原文：8x8 小图被上游按尺寸拒绝
        "The image length and width do not meet the model restrictions",
        "InvalidParameter: image format is not supported",
        "image too large: 12MB exceeds the limit",
        "url error, please check url",
        "bad request",
    ],
)
def test_non_capability_errors_are_not_no_vision(detail):
    assert _looks_like_no_vision(detail) is False


@pytest.mark.parametrize(
    "detail",
    [
        "does not support image input",
        "The model does not support vision input",
        "this is a text-only model",
        "当前模型不支持图片输入",
    ],
)
def test_capability_errors_are_still_no_vision(detail):
    assert _looks_like_no_vision(detail) is True


# ── W5B：温度上界 ────────────────────────────────────────────────────────


class _FakeResp:
    status_code = 200
    reason_phrase = "OK"

    def json(self):
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }


class _FakeClient:
    """记录请求体，用来断言真正发出去的 temperature。"""

    def __init__(self):
        self.body: dict = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, _url, **kwargs):
        self.body = kwargs.get("json") or {}
        return _FakeResp()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [2.0, 2, 5.0])
async def test_temperature_never_reaches_upstream_as_2(raw):
    """2.0 是不合法值（[0,2) 半开）：出口处必须钳到 1.99，而不是把 400 甩给用户。"""
    client = _FakeClient()
    cfg = LlmConfig(provider="qwen", model="m", api_base="https://x/v1", api_key="k")

    await chat_completion(
        cfg, [{"role": "user", "content": "hi"}], temperature=raw, client_factory=lambda: client
    )

    assert client.body["temperature"] == pytest.approx(_MAX_TEMPERATURE)
    assert client.body["temperature"] < 2.0


@pytest.mark.asyncio
async def test_normal_temperature_is_passed_through():
    client = _FakeClient()
    cfg = LlmConfig(provider="qwen", model="m", api_base="https://x/v1", api_key="k")

    await chat_completion(
        cfg, [{"role": "user", "content": "hi"}], temperature=1.3, client_factory=lambda: client
    )

    assert client.body["temperature"] == pytest.approx(1.3)


def test_body_stays_json_serializable_after_clamp():
    """钳制走的是 float 路径，别把 1.99 变成字符串塞进请求体。"""
    assert isinstance(_MAX_TEMPERATURE, float)
    assert json.dumps({"temperature": _MAX_TEMPERATURE})


# ── O4：模型地址不可达的归类 ──────────────────────────────────────────────


class _ConnectFailClient:
    """连不上：在 post 阶段抛 httpx 传输层异常（真机 O4 的形态）。"""

    def __init__(self, exc: Exception):
        self.exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, *_args, **_kwargs):
        raise self.exc


def _cfg() -> LlmConfig:
    return LlmConfig(
        provider="qwen",
        model="qwen3.8-max",
        api_base="http://127.0.0.1:9/v1",
        api_key="k",
    )


@pytest.mark.asyncio
async def test_connect_error_names_the_model_and_api_base():
    """旧行为：冒到 classify 报 HTTP_CONNECTION_ERROR「无法建立连接」，
    既不带模型名，又把人引去查 HTTP 节点。现在必须落在 LLM_API_ERROR 且说清打的是谁。"""
    with pytest.raises(ClassifiedError) as ei:
        await chat_completion(
            _cfg(),
            [{"role": "user", "content": "hi"}],
            client_factory=lambda: _ConnectFailClient(
                httpx.ConnectError("All connection attempts failed")
            ),
        )

    err = ei.value
    assert err.code == ErrorCode.LLM_API_ERROR
    assert "qwen3.8-max" in err.message
    assert "127.0.0.1:9" in err.message
    assert err.detail.get("api_base") == "http://127.0.0.1:9/v1"


@pytest.mark.asyncio
async def test_other_transport_errors_also_land_on_llm_api_error():
    """代理握手失败/连接被重置这类非 ConnectError 的传输异常，同样不能带 HTTP 字样。"""
    with pytest.raises(ClassifiedError) as ei:
        await chat_completion(
            _cfg(),
            [{"role": "user", "content": "hi"}],
            client_factory=lambda: _ConnectFailClient(
                httpx.ReadError("connection reset by peer")
            ),
        )

    assert ei.value.code == ErrorCode.LLM_API_ERROR
    assert "HTTP" not in ei.value.message
    assert "qwen3.8-max" in ei.value.message


@pytest.mark.parametrize("node_type", ["llm", "parameter_extractor", "question_classifier"])
def test_classify_fallback_keeps_model_nodes_out_of_http_codes(node_type):
    """兜底分支：SDK 原生端点那条路径不经过 chat_completion 的包装。"""
    info = classify(httpx.ConnectError("connection refused"), node_type)
    assert info.code == ErrorCode.LLM_API_ERROR
    assert "HTTP" not in info.message


def test_classify_still_reports_http_nodes_as_http_errors():
    """http_request 节点的口径不能被动到 —— 它确实就是 HTTP 层的问题。"""
    info = classify(httpx.ConnectError("connection refused"), "http_request")
    assert info.code == ErrorCode.HTTP_CONNECTION_ERROR
