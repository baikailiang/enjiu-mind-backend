"""工作流 LLM 节点「吃图」的测试。

覆盖三块最容易出错、且出错了很难看出来的地方：

1. **地址清单归一化**：变量解析后可能是字符串、数组、嵌套数组，超 4 张要截断；
2. **取值与校验**：data URL 解码、魔数判类型（不信扩展名也不全信 Content-Type）、
   体积上限、私网拦截、403 / HTML 登录页；
3. **协议改写与失败归因**：DashScope 原生端点（`.../api/v1`）带图时必须改写成
   兼容端点；纯文本不动；上游说「不认图」要归成 MODEL_NO_VISION 而不是裸 400；
   带图返回空正文要报错而不是把空串交给下游。
"""
from __future__ import annotations

import base64
import json

import pytest

from app.core.workflow_engine import image_input
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors import llm as wf_llm
from app.core.workflow_engine.executors.llm import LlmConfig, chat_completion

# 1x1 透明 PNG（合法魔数），够用来测「类型判定 + base64 往返」
_PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_PNG_1PX).decode("ascii")


# ── 地址清单 ─────────────────────────────────────────────────────────────


def test_normalize_refs_flattens_dedupes_and_limits():
    refs = image_input.normalize_refs(
        [
            "https://a/1.png",
            ["https://a/2.png", "  https://a/3.png  "],
            {"url": "https://a/4.png"},
            "https://a/1.png",  # 重复
            "",  # 空
            "https://a/5.png",  # 超上限
        ]
    )
    assert refs == [
        "https://a/1.png",
        "https://a/2.png",
        "https://a/3.png",
        "https://a/4.png",
    ]
    assert image_input.count_refs(["a", "b", "c", "d", "e"]) == 5


def test_message_has_images_detects_content_array():
    text_only = [{"role": "user", "content": "hi"}]
    with_image = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": _PNG_DATA_URL}},
            ],
        }
    ]
    assert image_input.message_has_images(text_only) is False
    assert image_input.message_has_images(with_image) is True


def test_build_user_content_puts_text_first_and_respects_detail():
    part = image_input.ImagePart(
        data_url=_PNG_DATA_URL, mime="image/png", size=len(_PNG_1PX), source="data-url", origin="x"
    )
    content = image_input.build_user_content("图里是什么", [part], "high")
    assert content[0] == {"type": "text", "text": "图里是什么"}
    assert content[1]["image_url"]["detail"] == "high"

    # auto 是各家默认值，不显式传（个别网关不认这个键）
    auto = image_input.build_user_content("", [part], "auto")
    assert auto == [{"type": "image_url", "image_url": {"url": _PNG_DATA_URL}}]


# ── 取值与校验 ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_load_data_url_roundtrip():
    parts = await image_input.load_image_parts([_PNG_DATA_URL])
    assert len(parts) == 1
    assert parts[0].mime == "image/png"
    assert parts[0].source == "data-url"
    assert parts[0].size == len(_PNG_1PX)


@pytest.mark.asyncio
async def test_rejects_unsupported_declared_type():
    gif = "data:image/gif;base64," + base64.b64encode(b"GIF89a" + b"\x00" * 20).decode()
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts([gif])
    assert excinfo.value.code == ErrorCode.IMAGE_UNSUPPORTED_TYPE


@pytest.mark.asyncio
async def test_rejects_fake_extension_by_magic_bytes():
    """声明 image/png 但内容是 HTML：必须按魔数判出来，不能被声明骗过去。"""
    fake = "data:image/png;base64," + base64.b64encode(b"<html>login</html>").decode()
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts([fake])
    assert excinfo.value.code == ErrorCode.IMAGE_UNSUPPORTED_TYPE
    assert "不是 png / jpeg / webp" in excinfo.value.message


@pytest.mark.asyncio
async def test_rejects_oversized_image(monkeypatch):
    monkeypatch.setattr(image_input, "MAX_IMAGE_BYTES", 1024)
    big = _PNG_1PX + b"\x00" * 2000
    data_url = "data:image/png;base64," + base64.b64encode(big).decode()
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts([data_url])
    assert excinfo.value.code == ErrorCode.IMAGE_TOO_LARGE


@pytest.mark.asyncio
async def test_rejects_total_over_limit(monkeypatch):
    monkeypatch.setattr(image_input, "MAX_TOTAL_BYTES", len(_PNG_1PX))
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts([_PNG_DATA_URL, _PNG_DATA_URL], total_limit=1)
    assert excinfo.value.code == ErrorCode.IMAGE_TOO_LARGE


@pytest.mark.asyncio
async def test_rejects_unknown_scheme():
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts(["ftp://x/1.png"])
    assert excinfo.value.code == ErrorCode.IMAGE_UNSUPPORTED_TYPE


@pytest.mark.asyncio
async def test_private_host_is_blocked():
    """SSRF：私网地址直接拦，不发请求（URL_ALLOW_PRIVATE_HOSTS 默认 False）。"""
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts(["http://127.0.0.1:8000/secret.png"])
    assert excinfo.value.code == ErrorCode.IMAGE_FETCH_FAILED
    assert "私网" in excinfo.value.message


class _FakeStream:
    """httpx 的 stream() 上下文：可控状态码 / 响应头 / 分块正文。"""

    def __init__(self, *, status=200, headers=None, chunks=()):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = list(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk


class _FakeClient:
    def __init__(self, stream_resp):
        self._stream_resp = stream_resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, _method, _url):
        return self._stream_resp


def _patch_fetch(monkeypatch, stream_resp):
    from app.core.workflow_engine.executors import http as http_exec

    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(http_exec, "_guard_private_host", _noop)
    monkeypatch.setattr(http_exec, "_guard_redirect_hop", _noop)
    monkeypatch.setattr(
        image_input.httpx, "AsyncClient", lambda **_kwargs: _FakeClient(stream_resp)
    )


@pytest.mark.asyncio
async def test_fetch_url_ok(monkeypatch):
    _patch_fetch(
        monkeypatch,
        _FakeStream(
            headers={"content-type": "image/png"}, chunks=[_PNG_1PX[:10], _PNG_1PX[10:]]
        ),
    )
    parts = await image_input.load_image_parts(["https://cdn.example.com/a.png"])
    assert parts[0].mime == "image/png"
    assert parts[0].source == "url"
    assert parts[0].origin == "https://cdn.example.com/a.png"


@pytest.mark.asyncio
async def test_fetch_403_is_classified(monkeypatch):
    _patch_fetch(monkeypatch, _FakeStream(status=403))
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts(["https://cdn.example.com/a.png"])
    assert excinfo.value.code == ErrorCode.IMAGE_FETCH_FAILED
    assert "防盗链" in excinfo.value.suggestion


@pytest.mark.asyncio
async def test_fetch_html_login_page_is_classified(monkeypatch):
    _patch_fetch(
        monkeypatch,
        _FakeStream(headers={"content-type": "text/html; charset=utf-8"}, chunks=[b"<html>"]),
    )
    with pytest.raises(ClassifiedError) as excinfo:
        await image_input.load_image_parts(["https://cdn.example.com/a.png"])
    assert excinfo.value.code == ErrorCode.IMAGE_UNSUPPORTED_TYPE
    assert "不是图片" in excinfo.value.message


# ── 协议改写 ─────────────────────────────────────────────────────────────


def test_vision_cfg_rewrites_dashscope_native_endpoint():
    """视觉记录登记在 `/api/v1`：带图时必须换到兼容端点，否则一律 url error。"""
    cfg = LlmConfig(
        provider="qwen",
        model="qwen3.8-max",
        api_base="https://llm-abc.cn-beijing.maas.aliyuncs.com/api/v1",
        api_key="k",
    )
    assert (
        wf_llm._vision_cfg(cfg).api_base
        == "https://llm-abc.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    )


@pytest.mark.parametrize(
    "api_base",
    [
        "https://llm-abc.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        "https://api.deepseek.com/v1",
        "http://host:8000/api/v1",  # 自建网关：不是阿里云，别动它
        "https://open.bigmodel.cn/api/paas/v4",
        "https://ark.cn-beijing.volces.com/api/v3",
    ],
)
def test_vision_cfg_leaves_other_endpoints_alone(api_base):
    cfg = LlmConfig(provider="x", model="m", api_base=api_base, api_key="k")
    assert wf_llm._vision_cfg(cfg).api_base == api_base


# ── chat_completion：请求地址、失败归因、空正文 ─────────────────────────


class _FakeHttpResp:
    def __init__(self, *, status=200, payload=None, body=b""):
        self.status_code = status
        self._payload = payload or {}
        self._body = body
        self.reason_phrase = "ERR"

    def read(self) -> bytes:
        return self._body

    def json(self):
        return self._payload


class _FakePostClient:
    """非流式路径：async with client → client.post(...)"""

    def __init__(self, resp):
        self._resp = resp
        self.urls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **_kwargs):
        self.urls.append(url)
        return self._resp


_IMAGE_MESSAGES = [
    {
        "role": "user",
        "content": [
            {"type": "text", "text": "图里的数字是多少"},
            {"type": "image_url", "image_url": {"url": _PNG_DATA_URL}},
        ],
    }
]


@pytest.mark.asyncio
async def test_image_request_uses_compat_endpoint_and_passes_content_array():
    cfg = LlmConfig(
        provider="qwen",
        model="qwen3.8-max",
        api_base="https://llm-abc.cn-beijing.maas.aliyuncs.com/api/v1",
        api_key="k",
    )
    resp = _FakeHttpResp(
        payload={
            "choices": [{"message": {"content": "8371"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 6},
        }
    )
    client = _FakePostClient(resp)

    text, usage, _finish = await chat_completion(
        cfg, _IMAGE_MESSAGES, client_factory=lambda: client
    )

    assert text == "8371"
    assert usage.prompt_tokens == 80
    # 地址被改写到兼容端点，而不是原样打到 /api/v1/chat/completions
    assert client.urls == [
        "https://llm-abc.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions"
    ]


@pytest.mark.asyncio
async def test_no_vision_error_is_classified():
    cfg = LlmConfig(provider="deepseek", model="deepseek-flash", api_base="https://api.deepseek.com/v1", api_key="k")
    resp = _FakeHttpResp(
        status=400,
        body=json.dumps({"error": {"message": "does not support image input"}}).encode(),
    )
    with pytest.raises(ClassifiedError) as excinfo:
        await chat_completion(cfg, _IMAGE_MESSAGES, client_factory=lambda: _FakePostClient(resp))
    assert excinfo.value.code == ErrorCode.MODEL_NO_VISION
    assert "视觉理解" in excinfo.value.suggestion


@pytest.mark.asyncio
async def test_non_image_400_stays_llm_api_error():
    """纯文本调用的 400 不该被误判成「模型不认图」。"""
    cfg = LlmConfig(provider="deepseek", model="deepseek-chat", api_base="https://api.deepseek.com/v1", api_key="k")
    resp = _FakeHttpResp(status=400, body=b'{"error":{"message":"bad request"}}')
    with pytest.raises(ClassifiedError) as excinfo:
        await chat_completion(
            cfg, [{"role": "user", "content": "hi"}], client_factory=lambda: _FakePostClient(resp)
        )
    assert excinfo.value.code == ErrorCode.LLM_API_ERROR


@pytest.mark.asyncio
async def test_empty_body_with_images_raises():
    """实测：带图 + max_tokens 太小 → 200 / finish_reason=stop / 正文空串。"""
    cfg = LlmConfig(provider="qwen", model="qwen3.8-max", api_base="https://api.deepseek.com/v1", api_key="k")
    resp = _FakeHttpResp(
        payload={
            "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 32},
        }
    )
    with pytest.raises(ClassifiedError) as excinfo:
        await chat_completion(cfg, _IMAGE_MESSAGES, client_factory=lambda: _FakePostClient(resp))
    assert excinfo.value.code == ErrorCode.LLM_EMPTY_RESPONSE
    assert "max_tokens" in excinfo.value.suggestion
    # 已经花掉的用量要带出去，否则成本统计会偏低
    assert excinfo.value.usage is not None


@pytest.mark.asyncio
async def test_empty_body_without_images_stays_silent():
    """纯文本的空正文维持原行为（部分网关就是会这样），不新增失败。"""
    cfg = LlmConfig(provider="deepseek", model="deepseek-chat", api_base="https://api.deepseek.com/v1", api_key="k")
    resp = _FakeHttpResp(payload={"choices": [{"message": {"content": ""}}]})
    text, _usage, _finish = await chat_completion(
        cfg, [{"role": "user", "content": "hi"}], client_factory=lambda: _FakePostClient(resp)
    )
    assert text == ""


# ── 4xx 的响应体必须能读出来（流式也不例外）────────────────────────────────
class _FakeStreamResp:
    """流式分支的响应：只能 await aread()，同步 read() 会像 httpx 一样拿不到内容。"""

    def __init__(self, *, status: int, body: bytes):
        self.status_code = status
        self._body = body
        self.reason_phrase = "Bad Request"

    async def aread(self) -> bytes:
        return self._body

    def read(self) -> bytes:
        raise RuntimeError("response is streaming; use aread()")

    async def aiter_lines(self):
        return
        yield ""  # pragma: no cover - 只是让它成为异步生成器

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeStreamClient:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, *_args, **_kwargs):
        return self._resp


_IMAGE_TOO_SMALL_BODY = json.dumps(
    {
        "error": {
            "code": "invalid_parameter_error",
            "message": (
                "The image length and width do not meet the model restrictions. "
                "[height:1 or width:1 must be larger than 10]"
            ),
            "type": "invalid_request_error",
        }
    }
).encode()


@pytest.mark.asyncio
async def test_streaming_400_keeps_upstream_body():
    """流式下曾经的坑：resp.read() 读不到内容 → 只剩一句「400：Bad Request」。"""
    cfg = LlmConfig(provider="qwen", model="qwen3.8-max", api_base="https://api.deepseek.com/v1", api_key="k")
    resp = _FakeStreamResp(status=400, body=b'{"error":{"message":"quota exceeded"}}')

    with pytest.raises(ClassifiedError) as excinfo:
        await chat_completion(
            cfg, _IMAGE_MESSAGES, stream=True, client_factory=lambda: _FakeStreamClient(resp)
        )

    assert "quota exceeded" in excinfo.value.message
    assert "Bad Request" not in excinfo.value.message


@pytest.mark.asyncio
async def test_too_small_image_is_classified():
    """1×1 占位图：上游明确说长宽要 > 10px，应归成 IMAGE_TOO_SMALL 而不是裸 400。"""
    cfg = LlmConfig(provider="qwen", model="qwen3.8-max", api_base="https://api.deepseek.com/v1", api_key="k")
    resp = _FakeHttpResp(status=400, body=_IMAGE_TOO_SMALL_BODY)

    with pytest.raises(ClassifiedError) as excinfo:
        await chat_completion(cfg, _IMAGE_MESSAGES, client_factory=lambda: _FakePostClient(resp))

    assert excinfo.value.code == ErrorCode.IMAGE_TOO_SMALL
    assert "10px" in excinfo.value.suggestion
    assert "larger than 10" in excinfo.value.message


@pytest.mark.asyncio
async def test_streaming_too_small_image_is_classified():
    """流式 + 小图：既要归对类，也要把上游原文带出来。"""
    cfg = LlmConfig(provider="qwen", model="qwen3.8-max", api_base="https://api.deepseek.com/v1", api_key="k")
    resp = _FakeStreamResp(status=400, body=_IMAGE_TOO_SMALL_BODY)

    with pytest.raises(ClassifiedError) as excinfo:
        await chat_completion(
            cfg, _IMAGE_MESSAGES, stream=True, client_factory=lambda: _FakeStreamClient(resp)
        )

    assert excinfo.value.code == ErrorCode.IMAGE_TOO_SMALL
    assert "larger than 10" in excinfo.value.message
