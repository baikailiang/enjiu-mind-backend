"""前端提交 payload 与后端配置校验的契约测试。

这里的用例镜像前端 `add-data-wizard/utils.ts` 的 buildImportConfig：它按来源只序列化
后端真正消费的键。两边一旦漂移（前端加了后端不消费的字段，或后端收窄了键），
这些用例会直接失败——比在运行时被静默忽略要早得多。
"""
import pytest

from app.services import import_capabilities as ic
from app.services import url_config_options

# 与前端 buildImportConfig 的分支一一对应
URL_PAYLOAD = {
    "syncFrequency": "daily",
    "crawlDepth": 2,
    "maxPages": 500,
    "requestInterval": 500,
    "waitDuration": 0,
    "includePaths": "",
    "excludePaths": "",
    "includeAttachments": False,
    "attachmentFormats": [],
    "fileSizeMin": 0,
    "fileSizeMax": 100,
    "etagCheck": False,
    "archivedSnapshot": False,
}

TEXT_PAYLOAD = {
    "chunkStrategy": "semantic",
    "semanticSensitivity": "medium",
    "maxChunkSize": 512,
    "segmentLength": 512,
    "overlapChars": 50,
    # 图谱开关：向导勾选「构建知识图谱」时才带上（默认关不发这个键）
    "enable_kg": True,
    # vlmModel 只有从向导选了具体模型时才会带上，留空（服务端默认）时前端不发
    "advanced": {"imageParse": [], "vlmVendor": "qwen", "vlmModel": "qwen3-vl-plus"},
}

AUDIO_PAYLOAD = {
    "advanced": {"asrModel": "standard", "speakerId": False},
    "timeInterval": 30,
    "overlapTime": 5,
}

VIDEO_PAYLOAD = {
    "advanced": {
        "asrModel": "standard",
        "speakerId": False,
        "videoMode": "deep",
        "videoSampleRate": 2,
        "vlmVendor": "qwen",
        "vlmModel": "qwen3-vl-plus",
    },
    "timeInterval": 30,
    "overlapTime": 5,
}

MIXED_PAYLOAD = {
    **{k: v for k, v in TEXT_PAYLOAD.items() if k != "advanced"},
    "advanced": {
        **TEXT_PAYLOAD["advanced"],
        "asrModel": "standard",
        "speakerId": False,
        "videoMode": "fast",
        "videoSampleRate": 2,
    },
    "timeInterval": 30,
    "overlapTime": 5,
}



@pytest.mark.parametrize(
    "payload",
    [TEXT_PAYLOAD, AUDIO_PAYLOAD, VIDEO_PAYLOAD, MIXED_PAYLOAD],
    ids=["document", "audio", "video", "mixed"],
)
def test_file_payloads_pass_backend_validation(payload):
    ic.reject_unconsumed_keys(payload, has_url=False, has_files=True)
    picked = ic.split_config(payload, modality="file")
    assert ic.validate_file_config(picked) == picked


def test_url_payload_passes_backend_validation():
    ic.reject_unconsumed_keys(URL_PAYLOAD, has_url=True, has_files=False)
    picked = ic.split_config(URL_PAYLOAD, modality="url")
    assert picked == URL_PAYLOAD
    url_config_options.validate_url_config(picked)


def test_mixed_upload_splits_config_per_source():
    """混合上传时两条链路各取自己那一份，互不污染。"""
    payload = {**URL_PAYLOAD, **MIXED_PAYLOAD}
    ic.reject_unconsumed_keys(payload, has_url=True, has_files=True)

    url_part = ic.split_config(payload, modality="url")
    file_part = ic.split_config(payload, modality="file")

    assert set(url_part) == set(URL_PAYLOAD)
    assert "advanced" not in url_part
    assert "crawlDepth" not in file_part
    url_config_options.validate_url_config(url_part)
    ic.validate_file_config(file_part)


def test_removed_wizard_fields_are_rejected():
    """已从界面移除的字段不能再被后端默默接受。"""
    for key in (
        "embeddingModel",
        "crawlPreset",
        "crawlFilter",
        "extractPublisher",
        "tagSkills",
        "detectTimeliness",
        # 「问答对切分」策略下线时一并撤掉的键
        "qaMode",
    ):
        with pytest.raises(ValueError, match=key):
            ic.reject_unconsumed_keys({key: "x"}, has_url=True, has_files=True)


def test_removed_advanced_fields_are_rejected():
    for key in (
        "tableFormat",
        "layoutAnalysis",
        "stripHeaderFooter",
        "smartMetadataExtract",
        "protectTocStructure",
    ):
        with pytest.raises(ValueError, match=key):
            ic.validate_file_config({"advanced": {key: True}})
