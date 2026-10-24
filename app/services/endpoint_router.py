"""接口地址 → 协议归属的唯一判定处。

模型中心里每条记录只有一个 `api_base` 字符串，调用方却要据此决定用哪套协议：
DashScope SDK 的 `Generation.call` / `MultiModalConversation.call`、智谱 SDK、
火山 Ark SDK，还是兜底的 OpenAI 兼容 `{base}/chat/completions`。

这套判定原先散在三个 `is_*_base` 里，且阿里云那条用的是子串
`"/api/v1" in api_base` —— 自建 / 三方网关（vLLM、one-api、LiteLLM、FastGPT
的默认写法就是 `http://host:8000/api/v1`）会被误判成百炼原生端点，SDK 拿着别人
的域名去请求，报一个 `InvalidParameter: url error`，跟真实原因毫无关系。

本模块把判据收成一处，口径是 **host 锚定 + path 精确**：

- host 用 `urlsplit().hostname`（已小写、已剥掉 userinfo 与端口），只做等值 /
  后缀匹配。不用 `in`：`https://aliyuncs.com.evil.com/api/v1` 那种前缀欺骗、
  以及 `http://gw.internal/aliyuncs.com/api/v1` 这种路径里带域名的都不该命中。
- 阿里云的原生端点只认 `/api/v1` 或以 `/api/v1/` 开头的子路径（用户可能把完整
  服务地址粘进来了），归一化时截断回 `/api/v1`，免得 SDK 再拼一次路径变成双写。

调用方写一次 `classify(api_base)` 取 `Endpoint.kind` 即可，别再各自维护 probe
链（原先五个调用点各一份，加第四家厂商要改五处，`ingestion.py` 甚至用
`id(probe)` 反查模块）。各客户端模块里的 `is_dashscope_base` /
`is_dashscope_native_base` / `is_zhipu_base` / `is_volces_base` 保留成薄壳，
内部一律走 `classify` —— 函数名不变、调用点可渐进迁移，但判据只有这一份。
"""
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

# ── 协议归属 ──────────────────────────────────────────────────────────────
# dashscope-native：百炼 SDK 原生端点（…/api/v1），走 Generation /
#   MultiModalConversation
# dashscope-compat：百炼的 OpenAI 兼容端点（…/compatible-mode/v1），文本走
#   OpenAI 兼容流程（官方文档对多模态模型的推荐用法），向量 / 视觉仍走 SDK
# zhipu：open.bigmodel.cn，智谱 SDK
# volces：ark.*.volces.com，火山 Ark SDK（responses API）
# openai-compat：其余一律按 OpenAI 兼容协议
# unset：地址为空（既没登记也没配置）
KIND_DASHSCOPE_NATIVE = "dashscope-native"
KIND_DASHSCOPE_COMPAT = "dashscope-compat"
KIND_ZHIPU = "zhipu"
KIND_VOLCES = "volces"
KIND_OPENAI = "openai-compat"
KIND_UNSET = "unset"

# DashScope 原生端点路径；百炼所有业务空间 / 地域共用同一段路径
NATIVE_PATH = "/api/v1"

_ALIYUN_HOST_SUFFIX = ".aliyuncs.com"
_ZHIPU_HOST = "open.bigmodel.cn"
_VOLCES_HOST_SUFFIX = ".volces.com"
_VOLCES_HOST_PREFIX = "ark."

_LABELS = {
    KIND_DASHSCOPE_NATIVE: "DashScope 原生协议（Generation / MultiModalConversation）",
    KIND_DASHSCOPE_COMPAT: "DashScope 的 OpenAI 兼容端点",
    KIND_ZHIPU: "智谱 SDK",
    KIND_VOLCES: "火山 Ark SDK",
    KIND_OPENAI: "OpenAI 兼容协议",
    KIND_UNSET: "未配置接口地址",
}


@dataclass(frozen=True)
class Endpoint:
    """一次地址判定的结果。

    `base` 是归一化后的地址（原生端点会截断到 `…/api/v1`），**只给 DashScope
    原生分支和日志用**：OpenAI 兼容分支仍应使用调用方传入的原始地址，避免这一层
    悄悄改写别人的 URL。原地址没写 scheme 时按 https 补齐（阿里云只吃 https）。
    """

    kind: str
    base: str
    host: str
    path: str
    raw: str

    @property
    def label(self) -> str:
        """给人看的协议名，用在报错与日志里。"""
        return _LABELS.get(self.kind, self.kind)

    @property
    def looks_like_dashscope_native_path(self) -> bool:
        """路径长成原生端点、但域名不是阿里云 —— 自建网关最典型的踩坑形态。"""
        return self.kind == KIND_OPENAI and _is_native_path(self.path)

    def describe(self) -> str:
        """`host + path` 形式的简短描述，空地址给一句人话。"""
        if not self.host:
            return self.raw or "（空地址）"
        return f"{self.host}{self.path}"


def _split(raw: str) -> tuple[str, str, str, str]:
    """拆出 (scheme, netloc, host, path)。

    没写 scheme 的地址先补 `//` 再解析：`urlsplit("dashscope.aliyuncs.com/api/v1")`
    会把整串当成 path，host 就空了。解析不出的地址（纯路径、乱七八糟的字符串）
    原样退化成 path，host 为空 —— 判定结果必然不是任何厂商，落到 OpenAI 兼容。
    """
    candidate = raw if "://" in raw else "//" + raw
    try:
        parts = urlsplit(candidate)
    except ValueError:  # 端口非数字之类
        return "", "", "", raw.rstrip("/")
    if not parts.netloc:
        return "", "", "", raw.rstrip("/")
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")
    return parts.scheme or "", parts.netloc, host, path


def _is_native_path(path: str) -> bool:
    return path == NATIVE_PATH or path.startswith(NATIVE_PATH + "/")


def _canonical(scheme: str, netloc: str, path: str) -> str:
    if not netloc:
        return path
    return f"{scheme or 'https'}://{netloc}{path}"


def classify(api_base: Optional[str]) -> Endpoint:
    """判定地址归属哪套协议。纯函数、无 IO，可在任意调用点反复调用。"""
    raw = str(api_base or "").strip()
    if not raw:
        return Endpoint(kind=KIND_UNSET, base="", host="", path="", raw="")

    scheme, netloc, host, path = _split(raw)
    base = _canonical(scheme, netloc, path)

    if host.endswith(_ALIYUN_HOST_SUFFIX):
        if _is_native_path(path):
            # 截断到 /api/v1：粘了完整服务地址也能被 SDK 正确使用
            return Endpoint(
                kind=KIND_DASHSCOPE_NATIVE,
                base=_canonical(scheme, netloc, NATIVE_PATH),
                host=host,
                path=path,
                raw=raw,
            )
        return Endpoint(
            kind=KIND_DASHSCOPE_COMPAT, base=base, host=host, path=path, raw=raw
        )

    if host == _ZHIPU_HOST or host.endswith("." + _ZHIPU_HOST):
        return Endpoint(kind=KIND_ZHIPU, base=base, host=host, path=path, raw=raw)

    if host.startswith(_VOLCES_HOST_PREFIX) and host.endswith(_VOLCES_HOST_SUFFIX):
        return Endpoint(kind=KIND_VOLCES, base=base, host=host, path=path, raw=raw)

    return Endpoint(kind=KIND_OPENAI, base=base, host=host, path=path, raw=raw)


def dashscope_native_base(api_base: Optional[str]) -> str:
    """把登记地址换算成 DashScope SDK 的原生端点（`…/api/v1`）。

    三个模块原先各有一份同名逻辑（dashscope_client / dashscope_embedding_client
    / rerank_client），差异只在注释，合并到这里。

    - 阿里云域名：一律给 `{scheme}://{netloc}/api/v1`。兼容端点、只写了域名、
      或者粘了 `/api/v1/services/...` 完整地址的都能正确落位。
    - 其它地址：保持旧行为（只有 `…/compatible-mode/v1` 结尾才换算），不猜。
    """
    ep = classify(api_base)
    if ep.host.endswith(_ALIYUN_HOST_SUFFIX):
        scheme, netloc, _host, _path = _split(ep.raw)
        return _canonical(scheme, netloc, NATIVE_PATH)
    base = (ep.base or ep.raw).rstrip("/")
    suffix = "/compatible-mode/v1"
    if base.endswith(suffix):
        return base[: -len(suffix)] + NATIVE_PATH
    return base


def to_compat_base(api_base: Optional[str]) -> str:
    """把 DashScope 原生端点换算成同域的 OpenAI 兼容端点（agent 模式要 tool calling）。

    规则与 `executors/llm.py::_vision_cfg` 完全一致（带图请求也走兼容端点），
    这里只是把同一份换算抽出来给新链路用 —— 不改 `_vision_cfg`，避免动到
    已经真机验证过的视觉链路。

    非阿里云地址原样返回：不猜路径，让调用方按原地址发请求。
    """
    ep = classify(api_base)
    if ep.kind != KIND_DASHSCOPE_NATIVE:
        return ep.raw or (api_base or "")
    base = ep.base or ep.raw
    if not base.endswith(NATIVE_PATH):
        return base
    return base[: -len(NATIVE_PATH)] + "/compatible-mode/v1"
