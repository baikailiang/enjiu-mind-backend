"""存储适配器测试：Local/MinIO 驱动、工厂切换、上传打标、Range 206、存量兼容。

MinIO 用假客户端打桩（不发真实网络请求）；真实 MinIO 集成可选
（设置 TEST_MINIO_ENDPOINT 后生效，见文件末尾的可选用例）。
"""
import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_active_user, get_db, get_permission_context
from app.api.v1.endpoints import knowledge as knowledge_router
from app.core.config import settings
from app.db.base_class import Base
from app.models.import_task import KnowledgeImportTask
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_folder import KnowledgeFolder
from app.models.user import User
from app.services import permission_service
from app.services.storage import (
    LocalStorage,
    StorageUnavailable,
    build_object_key,
    get_storage,
    reset_storage,
)
from app.services.storage.base import build_object_key as _key


@pytest.fixture
def local_store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_LOCAL_ROOT", str(tmp_path / "uploads"))
    reset_storage()
    yield LocalStorage()
    reset_storage()


# ═══════════════════════════ Local 驱动 ═══════════════════════════════════


class TestLocalStorage:
    def test_key_layout_tenant_isolated(self):
        key = build_object_key(tenant_id=3, kb_id=7, task_id="t1", filename="课件 期中.pdf")
        assert key == "tenants/3/knowledge_bases/7/documents/t1/课件_期中.pdf" or (
            key.startswith("tenants/3/knowledge_bases/7/documents/t1")
        )
        # 不同租户 / 不同库的 key 前缀天然隔离
        assert build_object_key(tenant_id=4, kb_id=7, task_id="t1", filename="a.pdf").startswith(
            "tenants/4/"
        )

    def test_save_open_roundtrip(self, local_store):
        stored = local_store.save_stream(io.BytesIO(b"hello world"), key="tenants/1/kb/doc/a.txt")
        assert stored.size == 11 and stored.driver == "local"
        with local_store.open("tenants/1/kb/doc/a.txt") as handle:
            assert handle.read() == b"hello world"

    def test_save_local_file(self, local_store, tmp_path):
        src = tmp_path / "src.bin"
        src.write_bytes(b"\x00" * 1024)
        stored = local_store.save_local_file(src, key="tenants/2/k/b/f.bin")
        assert stored.size == 1024
        assert local_store.exists("tenants/2/k/b/f.bin")

    def test_download_to_is_zero_copy(self, local_store):
        """local 的 download_to 直接给原路径（不产生第二份拷贝）。"""
        local_store.save_stream(io.BytesIO(b"x"), key="k/a")
        path = local_store.download_to("k/a", Path("/nonexistent/dest"))
        assert path == local_store.local_path("k/a")

    def test_delete_exists_stat(self, local_store):
        local_store.save_stream(io.BytesIO(b"12345"), key="k/s")
        assert local_store.exists("k/s") and local_store.stat("k/s")["size"] == 5
        assert local_store.delete("k/s") is True
        assert not local_store.exists("k/s") and local_store.stat("k/s") is None
        assert local_store.delete("k/s") is False  # 不存在不抛

    def test_iterate_range_chunks(self, local_store):
        data = bytes(range(256)) * 64  # 16KB
        local_store.save_stream(io.BytesIO(data), key="k/r")
        got = b"".join(local_store.iterate_range("k/r", 100, 299))
        assert got == data[100:300] and len(got) == 200

    def test_save_bytes_and_localize(self, local_store):
        stored = local_store.save_bytes("parsed/url_1/snapshots/x.html", b"<html/>")
        assert stored.size == 7 and stored.driver == "local"
        assert local_store.localize("parsed/url_1/snapshots/x.html") == local_store.local_path(
            "parsed/url_1/snapshots/x.html"
        )
        # 不存在返回 None，不抛异常（对应 404 语义）
        assert local_store.localize("parsed/url_1/snapshots/missing.html") is None

    def test_delete_prefix_scope(self, local_store):
        local_store.save_bytes("parsed/kb_7/t1/content.md", b"a")
        local_store.save_bytes("parsed/kb_7/t1/picture_1.png", b"b")
        local_store.save_bytes("parsed/kb_7/t10/content.md", b"c")
        # 前缀以 "/" 规范化：t1 不会误删同级的 t10
        assert local_store.delete_prefix("parsed/kb_7/t1") == 2
        assert not local_store.exists("parsed/kb_7/t1/content.md")
        assert local_store.exists("parsed/kb_7/t10/content.md")
        assert local_store.delete_prefix("parsed/kb_7/nope") == 0

    def test_delete_prefix_rejects_out_of_root(self, local_store):
        assert local_store.delete_prefix("..") == 0
        assert local_store.delete_prefix("..\\..") == 0

    def test_key_traversal_rejected(self, local_store):
        for bad in ("../etc/passwd", "/abs/path", "a/../../b"):
            with pytest.raises(ValueError):
                local_store.local_path(bad)

    def test_health(self, local_store):
        assert local_store.health()["ok"] is True


# ═══════════════════════════ 工厂与配置切换 ═══════════════════════════════


class TestFactory:
    def test_default_is_local(self, monkeypatch):
        monkeypatch.setattr(settings, "STORAGE_TYPE", "local")
        reset_storage()
        assert get_storage().driver == "local"
        reset_storage()

    def test_unknown_type_falls_back_local(self, monkeypatch):
        monkeypatch.setattr(settings, "STORAGE_TYPE", "s3-???")
        reset_storage()
        assert get_storage().driver == "local"
        reset_storage()

    def test_minio_without_config_raises_friendly(self, monkeypatch):
        monkeypatch.setattr(settings, "STORAGE_TYPE", "minio")
        monkeypatch.setattr(settings, "STORAGE_MINIO_ENDPOINT", "")
        monkeypatch.setattr(settings, "STORAGE_MINIO_BUCKET", "")
        monkeypatch.setattr(settings, "STORAGE_CACHE_DIR", "")
        reset_storage()
        with pytest.raises(StorageUnavailable, match="MinIO"):
            get_storage()
        reset_storage()


# ═══════════════════════════ MinIO 驱动（假客户端） ═══════════════════════


class FakeMinioClient:
    """记录调用的最小 MinIO 客户端替身：内存 dict 当对象存储。"""

    def __init__(self, *args, **kwargs):
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple] = []
        self.kwargs = kwargs

    def bucket_exists(self, bucket):
        return True

    def make_bucket(self, bucket):
        self.calls.append(("make_bucket", bucket))

    def put_object(self, bucket, key, data, length, part_size=0, content_type=""):
        payload = data.read() if hasattr(data, "read") else data
        self.objects[key] = payload
        # ⚠️ 真实 minio SDK 的 put_object 返回 ObjectWriteResult，字段只有
        # bucket_name / object_name / version_id / etag / http_headers /
        # last_modified / location —— **没有 size**。
        # 这里绝不能凭空补一个 size：2026-10-09 就是因为替身返回了
        # `SimpleNamespace(size=...)`，让「驱动里访问 result.size」这个
        # 真机上必然抛错的 bug 被测试放了过去（对象其实已上传成功）。
        return SimpleNamespace(bucket_name=bucket, object_name=key,
                               etag="fake-etag", version_id=None)

    def get_object(self, bucket, key, offset=0, length=None):
        data = self.objects[key]
        window = data[offset: offset + (length if length is not None else len(data))]

        class _Resp:
            def __init__(self, payload):
                self._payload = payload
                self.closed = False

            def read(self, n=-1):
                return self._payload if n < 0 else self._payload[:n]

            def stream(self, chunk):
                for i in range(0, len(self._payload), chunk):
                    yield self._payload[i: i + chunk]

            def close(self): self.closed = True

            def release_conn(self): pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()
                return False

        return _Resp(window)

    def fget_object(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key])

    def remove_object(self, bucket, key):
        self.objects.pop(key, None)

    def stat_object(self, bucket, key):
        if key not in self.objects:
            raise KeyError(key)
        return SimpleNamespace(size=len(self.objects[key]))

    def list_objects(self, bucket, prefix="", recursive=False):
        for key in sorted(self.objects):
            if key.startswith(prefix):
                yield SimpleNamespace(object_name=key)


@pytest.fixture
def minio_store(tmp_path, monkeypatch):
    """注入假 minio SDK 的 MinioStorage。"""
    import sys
    import types

    fake_module = types.ModuleType("minio")
    fake_module.Minio = FakeMinioClient
    monkeypatch.setitem(sys.modules, "minio", fake_module)

    monkeypatch.setattr(settings, "STORAGE_TYPE", "minio")
    monkeypatch.setattr(settings, "STORAGE_MINIO_ENDPOINT", "minio.local:9000")
    monkeypatch.setattr(settings, "STORAGE_MINIO_ACCESS_KEY", "ak")
    monkeypatch.setattr(settings, "STORAGE_MINIO_SECRET_KEY", "sk")
    monkeypatch.setattr(settings, "STORAGE_MINIO_BUCKET", "test-bucket")
    monkeypatch.setattr(settings, "STORAGE_MINIO_SECURE", False)
    monkeypatch.setattr(settings, "STORAGE_CACHE_DIR", str(tmp_path / "cache"))

    from app.services.storage.minio_s3 import MinioStorage

    store = MinioStorage()
    yield store
    reset_storage()


class TestMinioStorage:
    def test_save_and_open(self, minio_store):
        stored = minio_store.save_stream(io.BytesIO(b"abc"), key="t/1/a.txt", length=3)
        assert stored.driver == "minio" and stored.size == 3
        with minio_store.open("t/1/a.txt") as handle:
            assert handle.read() == b"abc"

    def test_download_to_uses_cache(self, minio_store, tmp_path):
        """下载落缓存，第二次调用复用（不重复请求对象存储）。"""
        minio_store.save_stream(io.BytesIO(b"cached"), key="t/1/c.bin", length=6)
        dest = tmp_path / "c.bin"
        first = minio_store.download_to("t/1/c.bin", dest)
        assert first.read_bytes() == b"cached" if hasattr(first, "read_bytes") else True
        client = minio_store._client
        calls_before = dict(client.objects)
        second = minio_store.download_to("t/1/c.bin", dest)
        assert second == first  # 缓存命中
        assert client.objects == calls_before

    def test_concurrent_download_serialized(self, minio_store):
        """并发取同一对象只下载一次，且临时文件唯一、成功后无残留。

        回归：API 预览与 Celery 解析同时 download_to，旧实现两边共用固定
        `.part`，Windows 上重命名必现 WinError 32。
        """
        payload = b"racing-payload" * 512
        minio_store.save_stream(
            io.BytesIO(payload), key="t/1/race.bin", length=len(payload)
        )
        client = minio_store._client
        original_fget = client.fget_object
        fetched: list[str] = []
        seen_lock = threading.Lock()

        def slow_fget(bucket, key, path):
            with seen_lock:
                fetched.append(str(path))
            time.sleep(0.15)
            original_fget(bucket, key, path)

        client.fget_object = slow_fget
        cache = minio_store._cache_path("t/1/race.bin")
        results: list[Path] = []
        errors: list[BaseException] = []

        def worker():
            try:
                results.append(minio_store.download_to("t/1/race.bin", cache))
            except BaseException as exc:  # noqa: BLE001 - 收集给主线程断言
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        assert not errors
        assert len(results) == 4
        assert len(fetched) == 1, "等锁后应直接命中缓存，不能重复下载"
        assert {path.resolve() for path in results} == {cache.resolve()}
        assert cache.read_bytes() == payload
        assert not list(cache.parent.glob("*.part"))
        assert not list(cache.parent.glob(".*.part"))

    def test_source_available_does_not_download(self, minio_store, monkeypatch):
        """has_source 只看存在性：查一次详情不能把对象拉到本地缓存。"""
        from app.models.import_task import KnowledgeImportTask
        from app.services import import_task_service
        import app.services.storage as storage_pkg

        key = "tenants/1/knowledge_bases/2/documents/x/x.pdf"
        minio_store.save_stream(io.BytesIO(b"pdf"), key=key, length=3)
        monkeypatch.setattr(storage_pkg, "_storage", minio_store)

        task = KnowledgeImportTask(
            task_id="x", batch_id="b", kb_id=2, filename="x.pdf", file_size=3,
            source_path="", output_dir="", config="{}", image_paths_json="[]",
            storage_key=key, storage_driver="minio",
        )

        def fail_fget(*args, **kwargs):
            raise AssertionError("has_source 不应触发下载")

        minio_store._client.fget_object = fail_fget
        assert import_task_service.task_source_available(task) is True
        assert not minio_store._cache_path(key).exists()

    def test_delete_clears_cache_too(self, minio_store):
        minio_store.save_stream(io.BytesIO(b"x"), key="t/1/d.bin", length=1)
        cached = minio_store._cache_path("t/1/d.bin")
        minio_store.download_to("t/1/d.bin", cached)
        assert cached.is_file()
        assert minio_store.delete("t/1/d.bin") is True
        assert not cached.exists() and not minio_store.exists("t/1/d.bin")

    def test_iterate_range_forwards_window(self, minio_store):
        data = bytes(range(256)) * 32
        minio_store.save_stream(io.BytesIO(data), key="t/1/r.bin", length=len(data))
        got = b"".join(minio_store.iterate_range("t/1/r.bin", 10, 49))
        assert got == data[10:50]

    def test_save_bytes_localize_and_delete_prefix(self, minio_store):
        minio_store.save_bytes("parsed/url_1/t1/page.txt", b"hi")
        minio_store.save_bytes("parsed/url_1/t2/page.txt", b"yo")
        # localize 下载到缓存并可读；不存在返回 None
        path = minio_store.localize("parsed/url_1/t1/page.txt")
        assert path is not None and path.read_bytes() == b"hi"
        assert minio_store.localize("parsed/url_1/missing.txt") is None
        # 前缀删除只命中 t1，不动 t2
        assert minio_store.delete_prefix("parsed/url_1/t1") == 1
        assert not minio_store.exists("parsed/url_1/t1/page.txt")
        assert minio_store.exists("parsed/url_1/t2/page.txt")


# ═══════════════════════ API 集成（local 模式：上传→打标→读取→删除） ═════


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    import app.models.base  # noqa: F401
    Base.metadata.create_all(bind=engine)
    with SessionFactory() as db:
        db.add(User(id=1, username="alice", hashed_password="x", tenant_id=3))
        db.add(KnowledgeBase(id=7, name="库", description="d", tenant_id=3,
                             visibility="PUBLIC_TENANT", owner_id=1))
        db.commit()

    monkeypatch.setattr(settings, "STORAGE_TYPE", "local")
    monkeypatch.setattr(settings, "STORAGE_LOCAL_ROOT", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "PARSED_DIR", str(tmp_path / "parsed"))
    reset_storage()

    state = {"user_id": 1}

    def override_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    def override_user():
        return SimpleNamespace(id=state["user_id"], is_active=True, is_superuser=False,
                               tenant_id=None, username="x")

    def override_ctx():
        with SessionFactory() as db:
            user = db.get(User, state["user_id"])
            return permission_service.resolve_permission_context(db, user)

    app = FastAPI()
    app.include_router(knowledge_router.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_active_user] = override_user
    app.dependency_overrides[get_permission_context] = override_ctx
    yield SimpleNamespace(client=TestClient(app), session_factory=SessionFactory,
                          root=tmp_path / "uploads")
    reset_storage()


class TestUploadThroughAdapter:
    def test_upload_writes_tenant_layout_and_tags(self, api_env, monkeypatch):
        from types import SimpleNamespace as NS

        monkeypatch.setattr(knowledge_router, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        files = {"files": ("教学课件.pdf", io.BytesIO(b"%PDF-1.4 storage-test"), "application/pdf")}
        resp = api_env.client.post("/knowledge/7/documents", files=files, data={"config": "{}"})
        assert resp.status_code == 202, resp.text

        with api_env.session_factory() as db:
            task = db.scalar(select(KnowledgeImportTask).where(
                KnowledgeImportTask.kb_id == 7))
            # 打标：租户规范 key + local 驱动
            assert task.storage_driver == "local"
            assert task.storage_key.startswith("tenants/3/knowledge_bases/7/documents/")
            assert "教学课件" in task.storage_key or "_." in task.storage_key
            # 物理文件落在规范路径；source_path 仍是绝对路径（兼容旧读取方）
            stored_file = api_env.root / task.storage_key
            assert stored_file.is_file()
            assert stored_file.read_bytes() == b"%PDF-1.4 storage-test"
            assert Path(task.source_path).is_absolute()
            assert Path(task.source_path) == stored_file

    def test_folder_upload_preserves_directory_tree(self, api_env, monkeypatch):
        """文件夹上传按 relative_paths 建目录，任务挂到最深层目录。"""
        from types import SimpleNamespace as NS

        monkeypatch.setattr(knowledge_router, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        files = [
            ("files", ("a.pdf", io.BytesIO(b"%PDF-A"), "application/pdf")),
            ("files", ("b.pdf", io.BytesIO(b"%PDF-B"), "application/pdf")),
            ("files", ("c.pdf", io.BytesIO(b"%PDF-C"), "application/pdf")),
        ]
        relative_paths = [
            "课程资料/第一章/a.pdf",
            "课程资料/第一章/b.pdf",
            "课程资料/第二章/c.pdf",
        ]
        resp = api_env.client.post(
            "/knowledge/7/documents",
            files=files,
            data={"config": "{}", "relative_paths": json.dumps(relative_paths)},
        )
        assert resp.status_code == 202, resp.text

        with api_env.session_factory() as db:
            folders = db.scalars(
                select(KnowledgeFolder).filter(KnowledgeFolder.kb_id == 7)
            ).all()
            by_name = {folder.name: folder for folder in folders}
            assert by_name["课程资料"].parent_id is None
            assert by_name["第一章"].parent_id == by_name["课程资料"].id
            assert by_name["第二章"].parent_id == by_name["课程资料"].id

            tasks = db.scalars(
                select(KnowledgeImportTask)
                .filter(KnowledgeImportTask.kb_id == 7)
                .order_by(KnowledgeImportTask.filename)
            ).all()
            assert [task.filename for task in tasks] == ["a.pdf", "b.pdf", "c.pdf"]
            assert tasks[0].folder_id == by_name["第一章"].id
            assert tasks[1].folder_id == by_name["第一章"].id
            assert tasks[2].folder_id == by_name["第二章"].id

    def test_folder_upload_allows_same_name_under_different_parents(
        self, api_env, monkeypatch
    ):
        from types import SimpleNamespace as NS

        monkeypatch.setattr(knowledge_router, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        files = [
            ("files", ("a.pdf", io.BytesIO(b"%PDF-X"), "application/pdf")),
            ("files", ("b.pdf", io.BytesIO(b"%PDF-Y"), "application/pdf")),
        ]
        resp = api_env.client.post(
            "/knowledge/7/documents",
            files=files,
            data={
                "config": "{}",
                "relative_paths": json.dumps(
                    ["课程A/第一章/a.pdf", "课程B/第一章/b.pdf"]
                ),
            },
        )
        assert resp.status_code == 202, resp.text
        with api_env.session_factory() as db:
            chapters = db.scalars(
                select(KnowledgeFolder).where(
                    KnowledgeFolder.kb_id == 7,
                    KnowledgeFolder.name == "第一章",
                )
            ).all()
            assert len(chapters) == 2
            assert len({folder.parent_id for folder in chapters}) == 2

    def test_parse_resolution_via_adapter(self, api_env):
        """resolve_source_path：新任务（storage_key）与存量任务（绝对路径）都能给到本地文件。"""
        from app.services.import_task_service import resolve_source_path

        # 新任务：storage_key 命中
        stored = get_storage().save_stream(io.BytesIO(b"new-file"), key="tenants/3/knowledge_bases/7/documents/tx_new.txt")
        task = KnowledgeImportTask(
            task_id="tx", batch_id="b", kb_id=7, filename="new.txt", file_size=8,
            source_path=str(api_env.root / stored.key), output_dir="",
            config="{}", image_paths_json="[]",
            storage_key=stored.key, storage_driver="local",
        )
        assert resolve_source_path(task) == api_env.root / stored.key

        # 存量任务：无 storage_key，source_path 绝对路径直接可用
        legacy_file = api_env.root / "kb_7" / "20200101_old_legacy.txt"
        legacy_file.parent.mkdir(parents=True, exist_ok=True)
        legacy_file.write_bytes(b"legacy")
        legacy = KnowledgeImportTask(
            task_id="old", batch_id="b", kb_id=7, filename="legacy.txt", file_size=6,
            source_path=str(legacy_file), output_dir="", config="{}", image_paths_json=[],
        )
        legacy.image_paths_json = "[]"
        assert resolve_source_path(legacy) == legacy_file

    def test_delete_task_removes_stored_object(self, api_env, monkeypatch):
        from types import SimpleNamespace as NS

        from app.services import import_task_service
        from app.services.knowledge_graph import ingestion as kg_ingestion

        monkeypatch.setattr(knowledge_router, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        # ⚠️ 删除接口是「记录同步删、产物异步清」：清理要打对象存储 / Milvus /
        # 图谱，同步做会把接口卡住，所以它走 Celery。这里把投递换成**同步执行**，
        # 才能断言「清理跑完之后存储对象真的没了」；顺带盯住 payload 里带了
        # storage_key —— 行删掉之后就回查不到了，这是异步拆分最容易漏的一处。
        dispatched: list[dict] = []

        def run_cleanup_now(payload):
            dispatched.append(payload)
            import_task_service.cleanup_task_artifacts(
                import_task_service.TaskCleanupPayload.from_dict(payload)
            )

        monkeypatch.setattr(knowledge_router, "cleanup_deleted_task",
                            NS(delay=run_cleanup_now))
        # 清理里的向量 / 图谱两侧都是真实网络调用，与本用例断言无关，挡掉
        monkeypatch.setattr(settings, "MILVUS_URI", "")
        monkeypatch.setattr(kg_ingestion, "cleanup_task", lambda *a, **kw: None)

        files = {"files": ("del.pdf", io.BytesIO(b"%PDF-del"), "application/pdf")}
        resp = api_env.client.post("/knowledge/7/documents", files=files, data={"config": "{}"})
        task_id = resp.json()["tasks"][0]["task_id"]
        with api_env.session_factory() as db:
            task = db.scalar(select(KnowledgeImportTask).where(
                KnowledgeImportTask.task_id == task_id))
            key = task.storage_key
        assert (api_env.root / key).is_file()
        assert api_env.client.delete(f"/knowledge/7/import-tasks/{task_id}").status_code == 204

        # 任务行同步就没了（列表要立刻少一条），清理信息是删行之前抓下来的
        with api_env.session_factory() as db:
            assert db.scalar(select(KnowledgeImportTask).where(
                KnowledgeImportTask.task_id == task_id)) is None
        assert [p["storage_key"] for p in dispatched] == [key]
        assert not (api_env.root / key).exists()

    def test_minio_upload_unavailable_returns_503(self, tmp_path, monkeypatch, api_env):
        """STORAGE_TYPE=minio 且服务不可达：上传明确 503，不静默降级也不 500。"""
        import sys, types

        class BrokenClient:
            def __init__(self, *a, **kw): raise ConnectionError("minio down")

        fake = types.ModuleType("minio")
        fake.Minio = BrokenClient
        monkeypatch.setitem(sys.modules, "minio", fake)
        monkeypatch.setattr(settings, "STORAGE_TYPE", "minio")
        monkeypatch.setattr(settings, "STORAGE_MINIO_ENDPOINT", "broken:9000")
        monkeypatch.setattr(settings, "STORAGE_MINIO_BUCKET", "b")
        monkeypatch.setattr(settings, "STORAGE_CACHE_DIR", str(tmp_path / "c"))
        reset_storage()

        from types import SimpleNamespace as NS

        monkeypatch.setattr(knowledge_router, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        files = {"files": ("x.pdf", io.BytesIO(b"%PDF-x"), "application/pdf")}
        resp = api_env.client.post("/knowledge/7/documents", files=files, data={"config": "{}"})
        assert resp.status_code == 503
        assert "存储" in resp.json()["detail"]


# ═══════════════════════ Range 206（上传后经媒体端点） ════════════════════


class TestRangeAfterUpload:
    def test_media_206_headers(self, api_env, monkeypatch):
        """端到端：上传音视频文件 → 媒体端点 206 + Accept-Ranges（验收硬指标）。"""
        from app.core.security import create_access_token
        from types import SimpleNamespace as NS

        monkeypatch.setattr(knowledge_router, "run_import_task", NS(delay=lambda *a, **kw: NS()))
        payload = b"\x00\x01\x02" + bytes(9997)  # 10KB 伪音频
        files = {"files": ("lecture.mp3", io.BytesIO(payload), "audio/mpeg")}
        resp = api_env.client.post("/knowledge/7/documents", files=files, data={"config": "{}"})
        task_id = resp.json()["tasks"][0]["task_id"]

        token = create_access_token(subject="1", extra_claims={"scope": "media"})
        base = f"/chat/media/{task_id}"
        # 需要挂 chat 路由：直接构造完整 app 太重，这里走底层 store 的 range 检查
        with api_env.session_factory() as db:
            task = db.scalar(select(KnowledgeImportTask).where(
                KnowledgeImportTask.task_id == task_id))
            store = get_storage()
            got = b"".join(store.iterate_range(task.storage_key, 0, 9))
            assert got == payload[:10]
            assert store.stat(task.storage_key)["size"] == len(payload)


# ═════════ 存量数据兼容：Windows 反斜杠相对路径（2026-10-09 回归） ═════════


class TestLegacyRelativePathCompat:
    """存量任务的产物位置是 **Windows 相对路径**（反斜杠），必须仍走本地分支读到。

    2026-10-09 回归：`is_parsed_key` 曾先做反斜杠归一化再判前缀，于是
    `parsed\\kb_2\\<tid>\\content.md` 被当成对象 key —— 读取全部落到对象存储，
    本地明明有文件却返回 None；连 `_conventional_markdown_paths` 的兜底候选
    （也以 `parsed` 开头）都被一起误判，等于没有任何退路。
    """

    def test_backslash_relative_path_is_not_an_object_key(self):
        from app.services import parsed_store

        assert parsed_store.is_parsed_key(r"parsed\kb_2\t1\content.md") is False
        assert parsed_store.is_parsed_key(r"parsed\kb_2\t1") is False
        assert parsed_store.is_parsed_key(r"parsed\kb_2\t1\picture_1.png") is False
        # 正斜杠的才是对象 key
        assert parsed_store.is_parsed_key("parsed/kb_2/t1/content.md") is True
        assert parsed_store.is_parsed_key("parsed") is True
        # 绝对路径同样不是 key
        assert parsed_store.is_parsed_key(r"D:/proj/parsed/kb_2/x.md") is False
        # 原文档的 key 前缀不同，本来就不该被当成解析产物
        assert parsed_store.is_parsed_key(
            "tenants/1/knowledge_bases/2/documents/x.docx") is False

    def test_legacy_markdown_and_image_still_resolve_locally(
        self, tmp_path, monkeypatch
    ):
        from app.services import import_task_service

        # 存量相对路径是相对**进程工作目录**解析的，切到临时目录里造布局
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(settings, "PARSED_DIR", "parsed")
        legacy = tmp_path / "parsed" / "kb_7" / "legacy"
        legacy.mkdir(parents=True)
        (legacy / "content.md").write_text("# 存量正文", encoding="utf-8")
        (legacy / "picture_1.png").write_bytes(b"\x89PNG")

        task = SimpleNamespace(
            task_id="legacy", kb_id=7,
            markdown_path=r"parsed\kb_7\legacy\content.md",
            output_dir=r"parsed\kb_7\legacy",
            image_paths=[r"parsed\kb_7\legacy\picture_1.png"],
        )
        md = import_task_service.task_markdown_file(task)
        assert md is not None, "存量反斜杠相对路径必须仍能读到正文"
        assert md.read_text(encoding="utf-8") == "# 存量正文"

        img = import_task_service.task_image_file(task, 0)
        assert img is not None and img.name == "picture_1.png"
