"""导入能力清单与配置边界的测试。

重点不是校验取值细节（那由各 options_from_config 归一化），而是保证界面上能操作的
每一项都真的会被某条链路消费——不会被静默忽略。
"""
import pytest

from app.services import import_capabilities


def test_capabilities_cover_every_consumer_key():
    """清单里的键必须能被文件或 URL 链路之一消费。"""
    for item in import_capabilities.IMPORT_CAPABILITIES:
        assert item["applies_to"], f"{item['key']} 没有声明适用来源"
        assert item["status"] in {
            "implemented",
            "partial",
            "unimplemented",
            "unsupported",
        }


def test_partial_capabilities_declare_limitations():
    """部分实现的能力必须说明限制，否则前端无法如实提示。"""
    for item in import_capabilities.IMPORT_CAPABILITIES:
        if item["status"] == "partial":
            assert item.get("limitations"), f"{item['key']} 缺少 limitations"


def test_import_capabilities_returns_independent_copies():
    first = import_capabilities.import_capabilities()
    first[0]["applies_to"].append("mutated")
    second = import_capabilities.import_capabilities()
    assert "mutated" not in second[0]["applies_to"]


def test_split_config_keeps_url_keys_only():
    config = {
        "crawlDepth": 3,
        "maxPages": 100,
        "chunkStrategy": "semantic",
        "advanced": {"asrModel": "advanced"},
    }
    picked = import_capabilities.split_config(config, modality="url")
    assert picked == {"crawlDepth": 3, "maxPages": 100}


def test_split_config_keeps_file_keys_only():
    config = {
        "crawlDepth": 3,
        "chunkStrategy": "structure",
        "tableChunkSize": 1200,
        "advanced": {"asrModel": "advanced", "videoMode": "deep"},
    }
    picked = import_capabilities.split_config(config, modality="file")
    assert picked == {
        "chunkStrategy": "structure",
        "tableChunkSize": 1200,
        "advanced": {"asrModel": "advanced", "videoMode": "deep"},
    }


def test_split_config_drops_empty_advanced():
    picked = import_capabilities.split_config(
        {"advanced": {"crawlDepth": 2}}, modality="file"
    )
    assert "advanced" not in picked


def test_split_config_rejects_unknown_modality():
    with pytest.raises(ValueError, match="未知的导入来源"):
        import_capabilities.split_config({}, modality="mixed")


def test_validate_file_config_accepts_consumed_keys():
    config = {
        "chunkStrategy": "structure",
        "timeInterval": 45,
        "overlapTime": 5,
        "advanced": {
            "imageParse": ["visual_semantic"],
            "vlmVendor": "qwen",
            "vlmModel": "qwen3-vl-plus",
            "asrModel": "advanced",
            "speakerId": True,
            "videoMode": "deep",
            "videoSampleRate": 3,
        },
    }
    assert import_capabilities.validate_file_config(config) == config


def test_validate_file_config_rejects_unconsumed_top_level_key():
    with pytest.raises(ValueError, match="embeddingModel"):
        import_capabilities.validate_file_config({"embeddingModel": "bge-m3"})


def test_validate_file_config_rejects_unconsumed_advanced_key():
    with pytest.raises(ValueError, match="advanced.smartMetadataExtract"):
        import_capabilities.validate_file_config(
            {"advanced": {"smartMetadataExtract": True}}
        )


def test_validate_file_config_rejects_non_object_advanced():
    with pytest.raises(ValueError, match="advanced 必须是 JSON 对象"):
        import_capabilities.validate_file_config({"advanced": []})


def test_validate_file_config_allows_empty():
    assert import_capabilities.validate_file_config(None) == {}
    assert import_capabilities.validate_file_config({}) == {}


def test_reject_unconsumed_keys_allows_mixed_upload():
    config = {
        "crawlDepth": 2,
        "chunkStrategy": "semantic",
        "advanced": {"asrModel": "standard"},
    }
    import_capabilities.reject_unconsumed_keys(config, has_url=True, has_files=True)


def test_reject_unconsumed_keys_rejects_file_key_on_url_only():
    with pytest.raises(ValueError, match="chunkStrategy"):
        import_capabilities.reject_unconsumed_keys(
            {"chunkStrategy": "semantic"}, has_url=True, has_files=False
        )


def test_reject_unconsumed_keys_rejects_advanced_on_url_only():
    with pytest.raises(ValueError, match="advanced"):
        import_capabilities.reject_unconsumed_keys(
            {"advanced": {"asrModel": "advanced"}}, has_url=True, has_files=False
        )


def test_reject_unconsumed_keys_rejects_url_key_on_file_only():
    with pytest.raises(ValueError, match="crawlDepth"):
        import_capabilities.reject_unconsumed_keys(
            {"crawlDepth": 2}, has_url=False, has_files=True
        )
