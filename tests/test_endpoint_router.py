"""接口地址归属判定的测试（`app/services/endpoint_router.py`）。

这一层是「按地址选协议」的唯一判据，之前散成三个 `is_*_base` 且阿里云那条用
子串 `"/api/v1" in api_base`：自建 / 三方网关（vLLM、one-api、LiteLLM 的默认
写法就是 `http://host:8000/api/v1`）会被当成百炼原生端点，SDK 拿着别人的域名
去请求，报一个跟真实原因无关的 `url error`。

用例表的重点就是**别把自建网关当阿里云**，同时别把阿里云的合法形态判丢。
"""
import pytest

from app.services import endpoint_router
from app.services.endpoint_router import (
    KIND_DASHSCOPE_COMPAT,
    KIND_DASHSCOPE_NATIVE,
    KIND_OPENAI,
    KIND_UNSET,
    KIND_VOLCES,
    KIND_ZHIPU,
    classify,
)


@pytest.mark.parametrize(
    "api_base,kind",
    [
        # ── 阿里云原生端点：域名 + /api/v1 两个条件都成立 ──
        ("https://dashscope.aliyuncs.com/api/v1", KIND_DASHSCOPE_NATIVE),
        ("https://dashscope.aliyuncs.com/api/v1/", KIND_DASHSCOPE_NATIVE),
        ("https://dashscope-intl.aliyuncs.com/api/v1", KIND_DASHSCOPE_NATIVE),
        (
            "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com/api/v1",
            KIND_DASHSCOPE_NATIVE,
        ),
        # 没写 scheme 也要认（用户常见写法），按 https 补齐
        ("dashscope.aliyuncs.com/api/v1", KIND_DASHSCOPE_NATIVE),
        # 粘了完整服务地址：仍是原生端点，归一化时截断
        (
            "https://dashscope.aliyuncs.com/api/v1/services/aigc/"
            "text-generation/generation",
            KIND_DASHSCOPE_NATIVE,
        ),
        # ── 阿里云的 OpenAI 兼容端点：文本走兼容流程 ──
        (
            "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            KIND_DASHSCOPE_COMPAT,
        ),
        ("https://dashscope.aliyuncs.com/compatible-mode/v1", KIND_DASHSCOPE_COMPAT),
        ("https://dashscope.aliyuncs.com", KIND_DASHSCOPE_COMPAT),
        # ── 自建 / 三方网关：路径长得像原生端点也不算阿里云 ──
        ("http://localhost:8000/api/v1", KIND_OPENAI),  # vLLM
        ("http://127.0.0.1:4000/api/v1", KIND_OPENAI),  # one-api / new-api
        ("https://gateway.corp.com/api/v1", KIND_OPENAI),  # LiteLLM
        ("http://192.168.1.9:3000/api/v1", KIND_OPENAI),  # FastGPT
        # ── 前缀欺骗 / 路径里带域名：都不该命中 ──
        ("https://aliyuncs.com.evil.com/api/v1", KIND_OPENAI),
        ("http://gw.internal/aliyuncs.com/api/v1", KIND_OPENAI),
        ("http://gw.internal/open.bigmodel.cn/api/paas/v4", KIND_OPENAI),
        ("http://gw.internal/ark.cn-beijing.volces.com/api/v3", KIND_OPENAI),
        # ── 智谱 / 火山 ──
        ("https://open.bigmodel.cn/api/paas/v4", KIND_ZHIPU),
        ("https://ark.cn-beijing.volces.com/api/v3", KIND_VOLCES),
        ("https://ark.ap-southeast.volces.com/api/v3", KIND_VOLCES),
        # ── 其它厂商 ──
        ("https://api.deepseek.com/v1", KIND_OPENAI),
        ("https://open.bigmodel.cn.evil.com/api/paas/v4", KIND_OPENAI),
        # ── 空地址 ──
        ("", KIND_UNSET),
        (None, KIND_UNSET),
        ("   ", KIND_UNSET),
    ],
)
def test_classify(api_base, kind):
    assert classify(api_base).kind == kind


def test_native_path_is_truncated_to_api_v1():
    """完整服务地址也要归一化：否则 SDK 会再拼一次路径变成双写。"""
    ep = classify(
        "https://dashscope.aliyuncs.com/api/v1/services/aigc/"
        "text-generation/generation"
    )
    assert ep.base == "https://dashscope.aliyuncs.com/api/v1"
    assert ep.host == "dashscope.aliyuncs.com"
    assert ep.path.endswith("/generation")


def test_self_hosted_gateway_looks_like_native_path():
    """自建网关的诊断标记：给「url error」补提示时靠它区分成因。"""
    ep = classify("http://host:8000/api/v1")
    assert ep.looks_like_dashscope_native_path is True
    assert ep.describe() == "host/api/v1"
    # 阿里云原生端点不属于「路径像但域名不对」
    assert (
        classify("https://dashscope.aliyuncs.com/api/v1")
        .looks_like_dashscope_native_path
        is False
    )


@pytest.mark.parametrize(
    "api_base,expected",
    [
        # 兼容端点 → 原生端点
        (
            "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            "https://llm-xxxxxxxx.cn-beijing.maas.aliyuncs.com/api/v1",
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1/",
            "https://dashscope.aliyuncs.com/api/v1",
        ),
        # 只写了域名（缺路径）也补全
        (
            "https://dashscope.aliyuncs.com",
            "https://dashscope.aliyuncs.com/api/v1",
        ),
        # 没写 scheme
        (
            "dashscope.aliyuncs.com/api/v1",
            "https://dashscope.aliyuncs.com/api/v1",
        ),
        # 非阿里云地址：保持原样（不做猜测）
        ("http://127.0.0.1:9997/v1", "http://127.0.0.1:9997/v1"),
        ("https://api.deepseek.com/v1/", "https://api.deepseek.com/v1"),
    ],
)
def test_dashscope_native_base(api_base, expected):
    assert endpoint_router.dashscope_native_base(api_base) == expected


def test_probe_wrappers_share_one_judgement():
    """各客户端模块的薄壳必须和 classify 一致，避免又散出第二份判据。"""
    from app.services import dashscope_client, volces_client, zhipu_client

    native = "https://dashscope.aliyuncs.com/api/v1"
    compat = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    gateway = "http://host:8000/api/v1"

    assert dashscope_client.is_dashscope_base(native)
    assert dashscope_client.is_dashscope_base(compat)
    assert not dashscope_client.is_dashscope_base(gateway)

    assert dashscope_client.is_dashscope_native_base(native)
    assert not dashscope_client.is_dashscope_native_base(compat)
    assert not dashscope_client.is_dashscope_native_base(gateway)

    assert zhipu_client.is_zhipu_base("https://open.bigmodel.cn/api/paas/v4")
    assert not zhipu_client.is_zhipu_base("http://gw.internal/open.bigmodel.cn/v4")

    assert volces_client.is_volces_base("https://ark.cn-beijing.volces.com/api/v3")
    assert not volces_client.is_volces_base("https://ark.cn-beijing.volces.com.evil.com")
