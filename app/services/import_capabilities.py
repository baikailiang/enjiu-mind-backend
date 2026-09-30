"""知识导入向导可用能力清单。

这里的清单只描述当前代码路径确实消费的配置，前端不应自行扩展字段。
"""
from __future__ import annotations

from typing import Any

from app.core.config import settings
from app.services import url_config_options


IMPORT_CAPABILITIES: tuple[dict[str, Any], ...] = (
    {
        "key": "chunkStrategy",
        "status": "implemented",
        "value_type": "string",
        "default": "semantic",
        "applies_to": ["document", "image"],
        "description": "文档和图片 OCR 正文的分块策略。",
        "limitations": "可选 semantic、fixed；音视频固定使用时间轴分块。",
    },
    {
        "key": "semanticSensitivity",
        "status": "implemented",
        "value_type": "string",
        "default": "medium",
        "applies_to": ["document", "image"],
        "description": "语义分块灵敏度。",
    },
    {
        "key": "contentFormat",
        "status": "implemented",
        "value_type": "string",
        "default": "document",
        "applies_to": ["document"],
        "description": "文件内容形态：document 常规文档 / qa 问答对文档（一组问答一块，不做语义或定长切分）。",
        "limitations": "qa 只接受 txt、xlsx、csv，且文件里要能识别出问答结构。",
    },
    {
        "key": "maxChunkSize",
        "status": "implemented",
        "value_type": "integer",
        "default": settings.DOCUMENT_CHUNK_MAX_CHARS,
        "applies_to": ["document", "image"],
        "description": "语义分块的最大字符数。",
    },
    {
        "key": "segmentLength",
        "status": "implemented",
        "value_type": "integer",
        "default": settings.DOCUMENT_CHUNK_SEGMENT_LENGTH,
        "applies_to": ["document", "image"],
        "description": "固定长度分块的单块字数上限；切点会避开句子与表格/代码块，实际通常略短。",
    },
    {
        "key": "overlapChars",
        "status": "implemented",
        "value_type": "integer",
        "default": settings.DOCUMENT_CHUNK_OVERLAP_CHARS,
        "applies_to": ["document", "image"],
        "description": "固定长度分块的重叠字符数，最多取分段长度的一半（超出按一半处理）。",
    },
    {
        "key": "enable_kg",
        "status": "implemented",
        "value_type": "boolean",
        "default": False,
        "applies_to": ["document", "image", "audio", "video"],
        "description": "导入完成后用大模型抽取知识图谱（文档正文 / 图片 OCR /"
                       "音视频转写文本均可参与）。",
        "limitations": (
            "需要「模型中心 → 深度思考」有启用的模型；会消耗额外 Token 与解析时间。"
            "图谱抽取失败不影响文档解析与向量化。"
        ),
    },
    {
        "key": "kg_model_id",
        "status": "implemented",
        "value_type": "integer",
        "default": None,
        "applies_to": ["document", "image", "audio", "video"],
        "description": "知识图谱抽取用哪个深度思考模型（模型中心记录 id）。"
                       "不传就用服务端默认记录。",
        "limitations": "指定的记录被删除或停用时自动回落到默认记录，不会让图谱构建失败。",
    },
    {
        "key": "enable_overview",
        "status": "implemented",
        "value_type": "boolean",
        "default": True,
        "applies_to": ["document", "image", "audio", "video"],
        "description": "导入完成后是否生成知识概览与结构化知识点。",
        "limitations": "默认开启（旧行为）。传 false 才跳过；不传按开启处理，"
                       "老任务与旧前端不受影响。",
    },
    {
        "key": "overview_model_id",
        "status": "implemented",
        "value_type": "integer",
        "default": None,
        "applies_to": ["document", "image", "audio", "video"],
        "description": "知识概览用哪个深度思考模型（模型中心「深度思考」的记录 id）。"
                       "不传就用服务端默认记录。",
        "limitations": "指定的记录被删除或停用时自动回落到默认记录，不会让概览失败。",
    },
    {
        "key": "advanced.imageParse",
        "status": "implemented",
        "value_type": "string_list",
        "default": [],
        "applies_to": ["document", "image"],
        "description": "文档配图或独立图片的 OCR 后视觉理解模式。",
    },
    {
        "key": "advanced.vlmVendor",
        "status": "partial",
        "value_type": "string",
        "default": "",
        "applies_to": ["document", "image", "video"],
        "description": "视觉理解厂商；未配置可用凭据时只保留 OCR/抽帧结果。",
        "limitations": "需要服务端配置对应厂商凭据。",
    },
    {
        "key": "advanced.vlmModel",
        "status": "partial",
        "value_type": "string",
        "default": "",
        "applies_to": ["document", "image", "video"],
        "description": "视觉理解用该厂商下的哪个模型；留空则用服务端为该厂商配置的模型。",
        "limitations": "需要服务端配置对应厂商凭据。",
    },
    {
        "key": "advanced.asrModel",
        "status": "implemented",
        "value_type": "string",
        "default": "standard",
        "applies_to": ["audio", "video"],
        "description": "音视频语音识别模型档位。",
    },
    {
        "key": "advanced.speakerId",
        "status": "partial",
        "value_type": "boolean",
        "default": False,
        "applies_to": ["audio", "video"],
        "description": "音视频说话人识别。",
        "limitations": "需要服务端配置说话人模型。",
    },
    {
        "key": "advanced.videoMode",
        "status": "implemented",
        "value_type": "string",
        "default": "fast",
        "applies_to": ["video"],
        "description": "视频仅转写或转写加画面理解。",
    },
    {
        "key": "advanced.videoSampleRate",
        "status": "implemented",
        "value_type": "integer",
        "default": 2,
        "applies_to": ["video"],
        "description": "深度视频模式的抽帧间隔，单位为秒。",
    },
    {
        "key": "timeInterval",
        "status": "implemented",
        "value_type": "integer",
        "default": settings.AUDIO_CHUNK_INTERVAL_SEC,
        "applies_to": ["audio", "video"],
        "description": "音视频时间轴分块间隔。",
    },
    {
        "key": "overlapTime",
        "status": "implemented",
        "value_type": "integer",
        "default": settings.AUDIO_CHUNK_OVERLAP_SEC,
        "applies_to": ["audio", "video"],
        "description": "音视频时间轴分块重叠时长。",
    },
    *(
        {
            **item,
            "applies_to": ["url"],
            **(
                {"limitations": item["description"]}
                if item["status"] == "partial"
                else {}
            ),
        }
        for item in url_config_options.URL_CONFIG_OPTIONS
    ),
)


def import_capabilities() -> list[dict[str, Any]]:
    """返回独立字典，避免 API 层修改全局清单。"""
    return [
        {
            **item,
            "applies_to": list(item["applies_to"]),
            "default": list(item["default"])
            if isinstance(item["default"], list)
            else item["default"],
        }
        for item in IMPORT_CAPABILITIES
    ]


# 文件导入侧真正会被消费的键。URL 键单独由 url_crawler.validate_url_config 校验，
# 因为 URL 与文件走的是两条互不重叠的配置链路。
_FILE_MODALITIES = frozenset({"document", "image", "audio", "video"})
_FILE_CONFIG_KEYS = frozenset(
    item["key"]
    for item in IMPORT_CAPABILITIES
    if _FILE_MODALITIES.intersection(item["applies_to"])
)
_FILE_TOP_LEVEL_KEYS = frozenset(
    key for key in _FILE_CONFIG_KEYS if not key.startswith("advanced.")
)
_FILE_ADVANCED_KEYS = frozenset(
    key.removeprefix("advanced.")
    for key in _FILE_CONFIG_KEYS
    if key.startswith("advanced.")
)
_URL_CONFIG_KEYS = frozenset(
    item["key"] for item in IMPORT_CAPABILITIES if "url" in item["applies_to"]
)


def split_config(config: dict[str, Any], *, modality: str) -> dict[str, Any]:
    """从一份混合配置里取出某条链路会消费的键。

    向导允许一次同时提交文件和链接，但两者的配置不共享：URL 侧只认抓取参数，
    文件侧只认解析 / 分块 / 媒体参数。按来源切开可以避免把对方的键传下去后
    在解析阶段被静默丢掉。
    """
    if modality == "url":
        return {key: value for key, value in config.items() if key in _URL_CONFIG_KEYS}
    if modality != "file":
        raise ValueError(f"未知的导入来源：{modality}")

    picked = {
        key: value for key, value in config.items() if key in _FILE_TOP_LEVEL_KEYS
    }
    raw_advanced = config.get("advanced")
    if isinstance(raw_advanced, dict):
        advanced = {
            key: value
            for key, value in raw_advanced.items()
            if key in _FILE_ADVANCED_KEYS
        }
        if advanced:
            picked["advanced"] = advanced
    elif raw_advanced is not None:
        raise ValueError("config.advanced 必须是 JSON 对象")
    return picked


def reject_unconsumed_keys(
    config: dict[str, Any], *, has_url: bool, has_files: bool
) -> None:
    """拒绝当前来源组合下不会产生任何效果的键。

    不在这里放过未知键：界面上给出的每一项都应该真的改变导入结果，静默忽略会让
    用户以为配置生效了。
    """
    allowed: set[str] = set()
    if has_url:
        allowed |= set(_URL_CONFIG_KEYS)
    if has_files:
        allowed |= set(_FILE_TOP_LEVEL_KEYS) | {"advanced"}

    unsupported = sorted(set(config) - allowed)
    if unsupported:
        raise ValueError(f"当前导入来源不支持配置项：{', '.join(unsupported)}")

    raw_advanced = config.get("advanced")
    if not has_files and isinstance(raw_advanced, dict) and raw_advanced:
        raise ValueError("当前导入来源不支持配置项：advanced")


def validate_file_config(value: object) -> dict[str, Any]:
    """校验文件导入配置，拒绝不会产生任何效果的键。

    只做键层面的收口：具体取值仍由各 `options_from_config` 归一化，认不出的值会
    回落到默认档而不是让整批导入失败。这里挡住的是「界面上有、后端不消费」这类
    字段——静默忽略会让用户以为配置生效了。
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("config 必须是 JSON 对象")

    config = dict(value)
    raw_advanced = config.get("advanced")
    if raw_advanced is not None and not isinstance(raw_advanced, dict):
        raise ValueError("config.advanced 必须是 JSON 对象")

    unsupported = sorted(set(config) - _FILE_TOP_LEVEL_KEYS - {"advanced"})
    if unsupported:
        raise ValueError(f"文件导入不支持配置项：{', '.join(unsupported)}")

    if isinstance(raw_advanced, dict):
        unsupported_advanced = sorted(set(raw_advanced) - _FILE_ADVANCED_KEYS)
        if unsupported_advanced:
            raise ValueError(
                "文件导入不支持配置项："
                + ", ".join(f"advanced.{key}" for key in unsupported_advanced)
            )
    return config
