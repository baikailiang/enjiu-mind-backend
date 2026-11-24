"""内部路径脱敏。

把引擎工作区的绝对路径（如 `C:\\app\\agent-engine\\task-ws\\sid-xxx\\a.md`）
替换成用户可读的「工作区/a.md」。

只在**出站**时使用（REST 响应 / SSE 事件 / 产物元数据）；落库保留原文，
便于定位沙箱问题。

用户自己的文件路径（不含内部标记，如 `/Users/zhang/成绩单.pdf`）保持原样，
避免把真实文件名也改掉。
"""
from __future__ import annotations

import re
from typing import Any

from app.core.config import settings

#: 绝对路径：Windows 盘符（`C:\`）或 POSIX 根（`/`）。
_ABS_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/)(?:[^\s\"'`<>|()\[\]{}]+)")

#: Windows ACL 报错：里面含工作区绝对路径和 `grantWrite(...)` 调用。
_ACL_ERROR_RE = re.compile(
    r"SetNamedSecurityInfoW failed\s*\([^)]*\)\s*:?\s*(?:grantWrite\([^)]*\))?",
    re.IGNORECASE,
)
_GRANT_WRITE_RE = re.compile(r"grantWrite\([^)]*\)", re.IGNORECASE)

#: 默认标记：命中任一项才认为是「引擎内部路径」，否则原样返回。
#: 统一用正斜杠书写，匹配前会把待检文本也归一成正斜杠。
_DEFAULT_MARKERS: tuple[str, ...] = (
    "agent-engine",
    "enjiu-mind-backend",
    "python_workspace",
    "task-ws",
    "ws-task",
    "ws-document",
    "enjiu-task-ws",
    "runs/sid-",
    "app/data/ws-",
)


def _markers() -> tuple[str, ...]:
    """取配置里的标记；没配置时退回内置默认值。"""
    raw = str(getattr(settings, "INTERNAL_PATH_MARKERS", "") or "")
    items = tuple(item.strip().lower() for item in raw.split(",") if item.strip())
    return items or _DEFAULT_MARKERS


def _replace_path(match: re.Match[str], markers: tuple[str, ...]) -> str:
    raw = match.group(0)
    # 统一成正斜杠再匹配：markers 只需维护一种写法
    normalized = raw.lower().replace("\\", "/")
    if "/appdata/local/temp" in normalized or normalized.startswith("/tmp/"):
        return "临时目录"
    if not any(marker in normalized for marker in markers):
        return raw
    name = raw.rstrip("\\/").replace("\\", "/").split("/")[-1]
    if not name or name.lower().startswith("sid-"):
        return "工作区"
    return f"工作区/{name}"


def redact_internal_paths(text: str) -> str:
    """把内部绝对路径替换成「工作区/文件名」，其余内容原样保留。"""
    if not text:
        return text
    markers = _markers()
    result = _ABS_PATH_RE.sub(lambda match: _replace_path(match, markers), text)
    result = _ACL_ERROR_RE.sub("工作区权限初始化失败", result)
    return _GRANT_WRITE_RE.sub("工作区权限初始化失败", result)


def redact_paths_in_obj(value: Any) -> Any:
    """递归脱敏 dict / list / tuple 里的所有字符串。

    用于「出站统一出口」：一次覆盖 result、error、plan、tools、
    pending_input、SSE payload 等嵌套结构，避免逐个字段漏写。
    """
    if isinstance(value, str):
        return redact_internal_paths(value)
    if isinstance(value, dict):
        return {key: redact_paths_in_obj(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_paths_in_obj(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_paths_in_obj(item) for item in value)
    return value


def redact_file_name(name: str) -> str:
    """产物名：命中内部路径时只保留文件名，避免出现「工作区/a.md」。"""
    raw = name or ""
    redacted = redact_internal_paths(raw)
    if redacted == raw:
        return raw
    return redacted.replace("\\", "/").rsplit("/", 1)[-1]
