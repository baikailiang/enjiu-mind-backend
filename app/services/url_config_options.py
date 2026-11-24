"""URL 抓取配置的声明与校验。

单独成模块而不是留在 `url_crawler` 里：这份声明要被能力清单和 API 层引用，而
`url_crawler` 会连带 import Celery（经由 import_task_service）。抓取本身不需要
知道配置长什么样，声明也不需要知道抓取怎么跑，拆开后两边都能独立加载。
"""
from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.services import document_formats

# 附件格式白名单：键是前端传的格式名，值是允许的扩展名。
# 只支持这五类，不接受任意扩展名。
SUPPORTED_ATTACHMENT_FORMATS: dict[str, set[str]] = {
    "pdf": {".pdf"},
    "ppt": {".pptx"},
    "word": {".docx"},
    "excel": {".xlsx"},
    "image": set(document_formats.IMAGE_EXTENSIONS),
}

SYNC_FREQUENCIES = frozenset({"manual", "daily", "weekly", "monthly"})

URL_CONFIG_OPTIONS: tuple[dict[str, Any], ...] = (
    {
        "key": "syncFrequency",
        "status": "implemented",
        "value_type": "string",
        "default": "manual",
        "description": "来源同步频率；由来源调度器消费。",
    },
    {
        "key": "crawlDepth",
        "status": "implemented",
        "value_type": "integer",
        "default": 2,
        "description": "递归抓取深度，0 表示只抓取入口页面。",
    },
    {
        "key": "maxPages",
        "status": "implemented",
        "value_type": "integer",
        "default": 500,
        "description": "单次同步最多处理的页面数；服务端另有硬上限（默认 2000 页）。",
    },
    {
        "key": "requestInterval",
        "status": "implemented",
        "value_type": "integer",
        "default": 500,
        "description": "连续请求之间的最小间隔，单位为毫秒。",
    },
    {
        "key": "waitDuration",
        "status": "partial",
        "value_type": "number",
        "default": 0,
        "description": "请求之间的固定等待时间，单位为秒；不负责执行 JavaScript 或渲染动态页面。",
    },
    {
        "key": "timeout",
        "status": "implemented",
        "value_type": "number",
        "default": settings.URL_CRAWL_TIMEOUT,
        "description": "单次 HTTP 请求超时时间，单位为秒。",
    },
    {
        "key": "includePaths",
        "status": "implemented",
        "value_type": "string_list",
        "default": [],
        "description": "允许抓取的路径 glob；为空表示不额外限制。",
    },
    {
        "key": "excludePaths",
        "status": "implemented",
        "value_type": "string_list",
        "default": [],
        "description": "排除抓取的路径 glob。",
    },
    {
        "key": "includeAttachments",
        "status": "implemented",
        "value_type": "boolean",
        "default": False,
        "description": "是否导入页面链接中的受支持附件。",
    },
    {
        "key": "attachmentFormats",
        "status": "partial",
        "value_type": "string_list",
        "default": [],
        "description": "仅支持 pdf、ppt、word、excel、image 五类；不支持任意扩展名。",
    },
    {
        "key": "fileSizeMin",
        "status": "implemented",
        "value_type": "number",
        "default": 0,
        "description": "附件最小大小，单位为 MB。",
    },
    {
        "key": "fileSizeMax",
        "status": "implemented",
        "value_type": "number",
        "default": 100,
        "description": "附件最大大小，单位为 MB；小于等于 0 表示不设该项上限。",
    },
    {
        "key": "etagCheck",
        "status": "implemented",
        "value_type": "boolean",
        "default": False,
        "description": "使用 ETag 和 Last-Modified 条件请求检测页面是否变化。",
    },
    {
        "key": "archivedSnapshot",
        "status": "partial",
        "value_type": "boolean",
        "default": False,
        "description": "保存原始 HTML 快照；当前不提供快照浏览或下载接口。",
    },
)
_URL_CONFIG_BY_KEY = {item["key"]: item for item in URL_CONFIG_OPTIONS}


def url_config_options() -> list[dict]:
    """返回前端可展示的 URL 配置；列表之外的选项不会产生 URL 抓取效果。"""
    return [dict(item) for item in URL_CONFIG_OPTIONS]


def _config_number(value: object, key: str, *, minimum: float = 0) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} 必须是数字")
    try:
        result = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是数字") from exc
    if result < minimum:
        raise ValueError(f"{key} 不能小于 {minimum}")
    return result


def _config_integer(value: object, key: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} 必须是整数")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError(f"{key} 必须是整数")
    try:
        result = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} 必须是整数") from exc
    if isinstance(value, str) and value.strip() != str(result):
        raise ValueError(f"{key} 必须是整数")
    if result < minimum:
        raise ValueError(f"{key} 不能小于 {minimum}")
    return result


def _config_string_list(value: object, key: str) -> list[str]:
    if isinstance(value, str):
        values: list[object] = value.replace(",", "\n").splitlines()
    elif isinstance(value, list):
        values = value
    else:
        raise ValueError(f"{key} 必须是字符串或字符串数组")
    if not all(isinstance(item, str) for item in values):
        raise ValueError(f"{key} 必须是字符串数组")
    return [item.strip() for item in values if item.strip()]  # type: ignore[union-attr]


def validate_url_config(value: object) -> dict:
    """规范化 URL 配置并拒绝会被静默忽略的 URL 配置值。"""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("config 必须是 JSON 对象")
    config = dict(value)
    unsupported = sorted(set(config) - set(_URL_CONFIG_BY_KEY))
    if unsupported:
        raise ValueError(f"URL 导入不支持配置项：{', '.join(unsupported)}")
    if "syncFrequency" in config and config["syncFrequency"] not in SYNC_FREQUENCIES:
        raise ValueError("syncFrequency 不受支持")
    for key, raw in list(config.items()):
        if key in {"crawlDepth", "maxPages", "requestInterval"}:
            config[key] = _config_integer(raw, key)
        elif key in {"waitDuration", "timeout", "fileSizeMin", "fileSizeMax"}:
            config[key] = _config_number(raw, key)
        elif key in {"includePaths", "excludePaths", "attachmentFormats"}:
            config[key] = _config_string_list(raw, key)
        elif key in {"includeAttachments", "etagCheck", "archivedSnapshot"}:
            if not isinstance(raw, bool):
                raise ValueError(f"{key} 必须是布尔值")
    formats = config.get("attachmentFormats", [])
    unknown_formats = sorted(set(formats) - set(SUPPORTED_ATTACHMENT_FORMATS))
    if unknown_formats:
        raise ValueError(f"attachmentFormats 包含不支持的格式：{', '.join(unknown_formats)}")
    # fileSizeMax <= 0 表示不设上限，此时不比较；两项都缺省时也不需要比较。
    size_max = config.get("fileSizeMax", 100)
    if size_max > 0 and config.get("fileSizeMin", 0) > size_max:
        raise ValueError("fileSizeMin 不能大于 fileSizeMax")
    return config
