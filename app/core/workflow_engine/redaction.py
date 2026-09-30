"""
运行记录脱敏（安全审计 #10）。

工作流的节点诊断信息会落到 `wf_node_executions` / `wf_node_execution_logs`，
而 `GET /workflows/{id}/runs/{run_id}/logs` 对**同租户的任意成员**开放。
问题在于这些记录里存的是**运行时变量解析之后**的值：

- HTTP / 工具节点的请求头（`Authorization`、`X-API-Key`、Cookie…）常常是
  `{{#start_1.token#}}` 这类引用 —— 某个成员运行一次，就把自己（或上游）的
  密钥明文写进了所有人都能读的运行记录；
- 异常堆栈里也可能夹带密钥（`sk-...`、URL 上的 `?token=...`），而堆栈是整段
  原样落库的。

因此在**落库前**统一掩码，而不是靠「别让别的成员看日志」这种旁路。
注意只作用于诊断信息：节点的 `outputs` 是下游真正消费的数据，不做改动。
"""
import re
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MASK = "***"

#: 请求头里一律掩码的名字（规范化后比较：小写、去掉 - 和 _）
SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "xapikey",
        "apikey",
        "xauth",
        "xauthtoken",
        "xaccesstoken",
        "xtoken",
        "authentication",
        "token",
        "password",
        "secret",
        "apisecret",
        "xcsrftoken",
        "csrftoken",
        "sessionid",
    }
)

#: 名字里**包含**这些词就按敏感处理（用于查询参数与自由文本）
_SENSITIVE_HINTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "accesskey",
    "access_key",
    "credential",
    "signature",
    "authorization",
    "auth",
)

#: 严格模式（通用结构的键名）用的提示词：见 is_sensitive_name 的说明
_STRICT_KEY_HINTS = tuple(h for h in _SENSITIVE_HINTS if h != "auth")

#: 堆栈落库前的长度上限：完整堆栈对排错有用，但没必要把几 MB 的异常链写进行里
MAX_STACK_TRACE_CHARS = 8000
_TRUNCATED_SUFFIX = "\n...[堆栈过长已截断]"

_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9\-._~+/=]{8,}")
_KV_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token|auth[_-]?token|x-api-key|token|secret|"
    r"password|passwd|signature|credential)\b\s*[=:]\s*[\"']?([A-Za-z0-9\-._~+/=]{6,})"
)
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9\-_]{8,}")


def _normalized(name: str) -> str:
    return re.sub(r"[-_\s]", "", str(name or "")).lower()


def is_sensitive_name(name: str, *, strict: bool = False) -> bool:
    """这个名字看起来是不是在装凭据（请求头名 / 查询参数名通用）。

    `strict=True` 用于**通用结构**（节点 inputs、error_detail）的键名判定：
    那里会出现 `auth_type` / `auth_mode` 这类「描述凭据**种类**」的字段，
    值通常是 `none` / `bearer` / `api_key_query` —— 本身不是凭据。
    宽松模式下 "auth" 这个子串会把它们一并掩掉，诊断信息反而变少，
    所以严格模式只在「完整名字命中敏感名单」或「命中除 auth 之外的提示词」
    时才判定为敏感。真正的凭据（`Bearer xxx`、`?auth=xxx`）由
    `redact_mapping` 与 `redact_secrets` 负责，不受此影响。
    """
    norm = _normalized(name)
    if not norm:
        return False
    if norm in SENSITIVE_HEADER_NAMES:
        return True
    hints = _SENSITIVE_HINTS if not strict else _STRICT_KEY_HINTS
    return any(hint in norm for hint in hints)


def redact_mapping(mapping: Mapping[str, Any] | None) -> dict[str, str]:
    """把「名字敏感」的键的值替换成掩码，其余原样保留。

    请求头与查询参数通用：前者是 `Authorization` / `X-API-Key`，后者是
    `apikey` / `token` 这类放在 URL 上的令牌 —— 两者都可能来自运行时变量解析，
    也都只用于落库的诊断信息，不参与下游消费。

    返回值是**纯 str 字典**，保证能直接 JSON 序列化进 JSON 列。
    """
    if not mapping:
        return {}
    result: dict[str, str] = {}
    for key, value in mapping.items():
        text = "" if value is None else str(value)
        result[str(key)] = MASK if is_sensitive_name(key) else text
    return result


def redact_url(url: str) -> str:
    """掩码 URL 查询串里的敏感参数值（`?apikey=xxx` -> `?apikey=***`）。

    工具节点支持「把令牌放到查询参数里」（auth_type=api_key_query），
    而落到运行记录的 `actual_url` 是拼接之后的完整地址。
    """
    text = str(url or "")
    if not text or "?" not in text:
        return text
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not parts.query:
        return text
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not pairs:
        return text
    redacted = [(k, MASK if is_sensitive_name(k) else v) for k, v in pairs]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(redacted), parts.fragment)
    )


def redact_secrets(text: str) -> str:
    """掩码自由文本里的凭据样式片段（异常消息、堆栈、日志）。

    覆盖三类最常见的形态：`Bearer <token>`、`token=xxx` / `"api_key": "xxx"`
    这类键值对、以及 `sk-` 开头的密钥。是启发式匹配，宁可多掩一点。
    """
    if not text:
        return ""
    out = _BEARER_RE.sub(r"\1" + MASK, str(text))
    out = _KV_RE.sub(lambda m: f"{m.group(1)}={MASK}", out)
    out = _SK_RE.sub("sk-" + MASK, out)
    return out


def redact_stack(stack: str) -> str:
    """堆栈落库前的统一处理：掩码凭据 + 限制长度。"""
    text = redact_secrets(stack)
    if len(text) > MAX_STACK_TRACE_CHARS:
        return text[:MAX_STACK_TRACE_CHARS] + _TRUNCATED_SUFFIX
    return text


def redact_obj(obj: Any) -> Any:
    """递归脱敏一个可 JSON 序列化的结构（用于 `error_detail` 这类自由上下文）。

    规则：字典里「名字敏感」的项整值掩码；字符串按 `redact_secrets` 处理；
    列表逐项递归；其它类型原样返回。执行器不需要自己关心脱敏 —— 落库边界
    统一调用一次即可。
    """
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            if is_sensitive_name(key, strict=True):
                out[str(key)] = MASK
            else:
                out[str(key)] = redact_obj(value)
        return out
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, (list, tuple)):
        return [redact_obj(item) for item in obj]
    return obj
