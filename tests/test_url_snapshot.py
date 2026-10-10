"""URL 页面快照（对象存储 key）规则的测试。"""
import pytest

from app.core.config import settings
from app.services import url_crawler
from app.services.storage import get_storage, reset_storage


@pytest.fixture()
def local_store(tmp_path, monkeypatch):
    """.env 默认指向真实 MinIO；快照测试统一用本地存储，不打真实对象存储。"""
    monkeypatch.setattr(settings, "STORAGE_TYPE", "local")
    monkeypatch.setattr(settings, "STORAGE_LOCAL_ROOT", str(tmp_path / "store"))
    reset_storage()
    yield get_storage()
    reset_storage()


def test_snapshot_key_follows_content_hash_naming(local_store):
    # key 一律 "/" 分隔，按 source 隔离，按内容哈希命名
    assert (
        url_crawler.snapshot_key(7, "abc123")
        == "parsed/url_7/snapshots/abc123.html"
    )


def test_snapshot_exists_false_without_hash(local_store):
    assert url_crawler.snapshot_exists(1, None) is False
    assert url_crawler.snapshot_exists(1, "") is False


def test_snapshot_exists_requires_object(local_store):
    assert url_crawler.snapshot_exists(3, "abc") is False

    local_store.save_bytes(url_crawler.snapshot_key(3, "abc"), b"<html></html>")

    assert url_crawler.snapshot_exists(3, "abc") is True
    # 别的来源同名 hash 也不算存在：key 前缀按 source 隔离
    assert url_crawler.snapshot_exists(4, "abc") is False
    # snapshot_file 按需取回本地可读路径，内容与写入一致
    path = url_crawler.snapshot_file(3, "abc")
    assert path is not None and path.read_bytes() == b"<html></html>"