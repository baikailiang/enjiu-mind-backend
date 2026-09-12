"""URL 页面快照路径规则的测试。"""
from pathlib import Path

from app.core.config import settings
from app.services import url_crawler


def test_snapshot_file_follows_content_hash_naming():
    path = url_crawler.snapshot_file(7, "abc123")
    assert path == Path(settings.PARSED_DIR) / "url_7" / "snapshots" / "abc123.html"


def test_snapshot_exists_false_without_hash(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path))
    assert url_crawler.snapshot_exists(1, None) is False
    assert url_crawler.snapshot_exists(1, "") is False


def test_snapshot_exists_requires_file_on_disk(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path))
    assert url_crawler.snapshot_exists(3, "abc") is False

    target = url_crawler.snapshot_file(3, "abc")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"<html></html>")

    assert url_crawler.snapshot_exists(3, "abc") is True
    # 别的来源同名 hash 也不算存在：目录按 source 隔离
    assert url_crawler.snapshot_exists(4, "abc") is False
