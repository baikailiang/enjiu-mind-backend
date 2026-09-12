"""URL 抓取配置校验的测试。"""
import pytest

from app.services import url_config_options


def test_options_are_returned_as_copies():
    first = url_config_options.url_config_options()
    first[0]["status"] = "mutated"
    assert url_config_options.url_config_options()[0]["status"] != "mutated"


def test_every_option_declares_status_and_type():
    for item in url_config_options.URL_CONFIG_OPTIONS:
        assert item["status"] in {"implemented", "partial", "unsupported"}
        assert item["value_type"]
        assert item["description"]


def test_validate_normalizes_numeric_strings():
    config = url_config_options.validate_url_config(
        {"crawlDepth": "3", "maxPages": "200", "timeout": "15"}
    )
    assert config == {"crawlDepth": 3, "maxPages": 200, "timeout": 15.0}


def test_validate_splits_path_patterns():
    config = url_config_options.validate_url_config(
        {"includePaths": "*/news/*, */blog/*", "excludePaths": "*/login/*"}
    )
    assert config["includePaths"] == ["*/news/*", "*/blog/*"]
    assert config["excludePaths"] == ["*/login/*"]


def test_validate_rejects_unknown_key():
    with pytest.raises(ValueError, match="crawlPreset"):
        url_config_options.validate_url_config({"crawlPreset": "academic_site"})


def test_validate_rejects_unknown_sync_frequency():
    with pytest.raises(ValueError, match="syncFrequency"):
        url_config_options.validate_url_config({"syncFrequency": "hourly"})


def test_validate_rejects_unsupported_attachment_format():
    with pytest.raises(ValueError, match="attachmentFormats"):
        url_config_options.validate_url_config({"attachmentFormats": ["mp4"]})


def test_validate_rejects_boolean_as_number():
    with pytest.raises(ValueError, match="crawlDepth"):
        url_config_options.validate_url_config({"crawlDepth": True})


def test_validate_rejects_non_boolean_switch():
    with pytest.raises(ValueError, match="etagCheck"):
        url_config_options.validate_url_config({"etagCheck": "yes"})


def test_validate_rejects_negative_depth():
    with pytest.raises(ValueError, match="不能小于"):
        url_config_options.validate_url_config({"crawlDepth": -1})


def test_validate_rejects_inverted_file_size_range():
    with pytest.raises(ValueError, match="fileSizeMin"):
        url_config_options.validate_url_config({"fileSizeMin": 50, "fileSizeMax": 10})


def test_validate_allows_unbounded_file_size_max():
    config = url_config_options.validate_url_config(
        {"fileSizeMin": 50, "fileSizeMax": 0}
    )
    assert config == {"fileSizeMin": 50.0, "fileSizeMax": 0.0}


def test_validate_allows_empty():
    assert url_config_options.validate_url_config(None) == {}
    assert url_config_options.validate_url_config({}) == {}


def test_validate_rejects_non_object():
    with pytest.raises(ValueError, match="JSON 对象"):
        url_config_options.validate_url_config([])
