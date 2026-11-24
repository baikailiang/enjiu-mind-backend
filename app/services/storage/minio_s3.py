"""MinIO / S3 兼容驱动：私有化交付（数据不出校）。

- SDK 惰性导入：未安装 minio 包时选此驱动会得到人话错误（服务本身不崩，
  默认 STORAGE_TYPE=local 完全不依赖它）；
- 音视频 Range 播放：`iterate_range` 把字节区间转发给 MinIO（服务端切片），
  响应按块转发，**绝不把大文件整体读进内存**；
- 解析管线兼容：`download_to` 把对象落到本地缓存目录（存在即复用），
  docling / FunASR / ffmpeg 等本地消费者照常拿 Path 用。
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional
from uuid import uuid4

from app.core.config import settings
from app.services.storage.base import (
    BaseStorage,
    StorageError,
    StorageUnavailable,
    StoredObject,
)

log = logging.getLogger(__name__)

# MinIO 单次 get_object 的区间上限（S3 单请求 5GB 限制内取安全值）
_RANGE_CHUNK = 8 * 1024 * 1024

# 同一对象会被 API（预览/下载）与 Celery（解析）同时取用，必须跨进程串行。
# 锁等待上限按大文件下载留足余量；超时说明对端异常占锁，给可读错误而不是继续抢文件。
_DOWNLOAD_LOCK_TIMEOUT = 300.0
_LOCK_POLL_INTERVAL = 0.05


class _DownloadLockTimeout(RuntimeError):
    """等待同 key 下载锁超时（不是 MinIO 本身失败）。"""


def _cache_ready(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _lock_handle(handle, *, timeout: float) -> None:
    """对已打开的锁文件加跨进程独占锁（非阻塞轮询，超时抛 _DownloadLockTimeout）。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if time.monotonic() >= deadline:
                raise _DownloadLockTimeout(
                    f"等待下载锁超过 {timeout:.0f} 秒"
                ) from exc
            time.sleep(_LOCK_POLL_INTERVAL)


def _unlock_handle(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:  # 解锁失败不影响结果，关闭句柄时系统会释放
        pass


@contextmanager
def _exclusive_download_lock(lock_path: Path):
    """按缓存路径加跨进程锁；锁文件长期保留，删掉会引入新的竞态。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        _lock_handle(handle, timeout=_DOWNLOAD_LOCK_TIMEOUT)
        try:
            yield
        finally:
            _unlock_handle(handle)
    finally:
        handle.close()


class MinioStorage(BaseStorage):
    driver = "minio"

    def __init__(
        self,
        *,
        endpoint: Optional[str] = None,
        access_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        bucket: Optional[str] = None,
        secure: Optional[bool] = None,
        cache_dir: Optional[str | Path] = None,
    ):
        try:
            from minio import Minio
        except ImportError as exc:
            raise StorageUnavailable(
                "未安装 minio SDK（pip install minio），无法启用 MinIO 存储驱动"
            ) from exc

        self.endpoint = (endpoint or settings.STORAGE_MINIO_ENDPOINT).strip()
        self.bucket = (bucket or settings.STORAGE_MINIO_BUCKET).strip()
        self.access_key = (access_key or settings.STORAGE_MINIO_ACCESS_KEY).strip()
        self.secret_key = (secret_key or settings.STORAGE_MINIO_SECRET_KEY).strip()
        self.secure = (
            settings.STORAGE_MINIO_SECURE if secure is None else secure
        )
        if not self.endpoint or not self.bucket:
            raise StorageUnavailable(
                "MinIO 存储未配置完整（需要 STORAGE_MINIO_ENDPOINT 与 STORAGE_MINIO_BUCKET）"
            )
        cache = Path(cache_dir or settings.STORAGE_CACHE_DIR)
        self.cache_dir = cache if cache.is_absolute() else _project_root() / cache
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._client = Minio(
                self.endpoint,
                access_key=self.access_key,
                secret_key=self.secret_key,
                secure=self.secure,
            )
        except Exception as exc:  # noqa: BLE001 - SDK 构造期失败（连接/参数）
            raise StorageUnavailable(
                f"MinIO 客户端初始化失败（{self.endpoint}）：{exc}"
            ) from exc
        self._ensure_bucket()

    def _ensure_bucket(self) -> None:
        try:
            if not self._client.bucket_exists(self.bucket):
                self._client.make_bucket(self.bucket)
                log.info("MinIO 存储桶已创建：%s", self.bucket)
        except Exception as exc:  # noqa: BLE001 - 连不上给可操作的错误信息
            raise StorageUnavailable(
                f"MinIO 不可达（{self.endpoint}）：{exc}；"
                "请检查网络与凭据，或把 STORAGE_TYPE 切回 local"
            ) from exc

    def _cache_path(self, key: str) -> Path:
        path = Path(key)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"非法的存储 key：{key!r}")
        return self.cache_dir / path

    # ── 写入 ──────────────────────────────────────────────────────────────

    def save_stream(
        self,
        stream: BinaryIO,
        *,
        key: str,
        length: Optional[int] = None,
        content_type: str = "",
    ) -> StoredObject:
        try:
            if length is not None:
                result = self._client.put_object(
                    self.bucket, key, stream, length,
                    content_type=content_type or "application/octet-stream",
                )
            else:
                # 未知长度：SDK 支持 -1 长度走分片上传
                result = self._client.put_object(
                    self.bucket, key, stream, -1,
                    part_size=settings.STORAGE_MINIO_PART_SIZE,
                    content_type=content_type or "application/octet-stream",
                )
            # ⚠️ 不能用 result.size：minio SDK 的 ObjectWriteResult 只有
            # bucket_name / object_name / version_id / etag / http_headers /
            # last_modified / location，**没有 size** —— 访问它会抛 AttributeError，
            # 而那时对象其实已经写进桶里了，于是「上传成功却报失败」，
            # 调用方（upload_dir）还会因为 keys 尚未记录而不回滚，留下垃圾对象。
            # 长度已知时直接用入参；只有分片上传（length 未知）才回查一次。
            if length is not None:
                size = int(length)
            else:
                info = self._client.stat_object(self.bucket, key)
                size = int(info.size or 0)
            return StoredObject(key=key, size=size, driver=self.driver)
        except StorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise StorageError(f"MinIO 上传失败（{key}）：{exc}") from exc

    def save_local_file(self, path: Path, *, key: str, content_type: str = "") -> StoredObject:
        size = path.stat().st_size
        with open(path, "rb") as handle:
            return self.save_stream(
                handle, key=key, length=size, content_type=content_type
            )

    # ── 读取 ──────────────────────────────────────────────────────────────

    def open(self, key: str) -> BinaryIO:
        try:
            response = self._client.get_object(self.bucket, key)
            return response  # urllib3 响应流，支持 read()/close()，用完必须 close
        except Exception as exc:  # noqa: BLE001
            raise StorageError(f"MinIO 读取失败（{key}）：{exc}") from exc

    def download_to(self, key: str, dest: Path) -> Path:
        """下载到缓存目录（存在即复用），返回本地路径供解析管线使用。

        API 与 Celery 会并发取同一个对象：按 key 加跨进程锁串行下载，
        临时文件每次唯一、完成后原子替换。否则两边会抢同一个 `.part`，
        Windows 上重命名时直接 `WinError 32`（文件被另一进程占用）。
        """
        cached = self._cache_path(key)
        if _cache_ready(cached):
            return cached
        cached.parent.mkdir(parents=True, exist_ok=True)
        lock_path = cached.with_name(cached.name + ".lock")
        try:
            with _exclusive_download_lock(lock_path):
                # 等锁期间对端可能已经下载完成，命中缓存就不再重复拉取
                if _cache_ready(cached):
                    return cached
                tmp = cached.parent / f".{cached.name}.{uuid4().hex}.part"
                try:
                    self._client.fget_object(self.bucket, key, str(tmp))
                    os.replace(tmp, cached)
                    return cached
                finally:
                    # 只清自己这次的临时文件；成功替换后它已不存在
                    tmp.unlink(missing_ok=True)
        except _DownloadLockTimeout as exc:
            raise StorageError(
                f"MinIO 下载等待超时（{key}）：另一个进程正在下载同一对象，请稍后重试"
            ) from exc
        except StorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise StorageError(f"MinIO 下载失败（{key}）：{exc}") from exc

    def delete(self, key: str) -> bool:
        try:
            self._client.remove_object(self.bucket, key)
            # 顺手清本地缓存副本
            self._cache_path(key).unlink(missing_ok=True)
            return True
        except Exception:  # noqa: BLE001 - 对象不存在按 False 处理
            return False

    def exists(self, key: str) -> bool:
        try:
            return self._client.stat_object(self.bucket, key) is not None
        except Exception:  # noqa: BLE001
            return False

    def stat(self, key: str) -> Optional[dict[str, Any]]:
        try:
            info = self._client.stat_object(self.bucket, key)
            return {"size": int(info.size or 0)}
        except Exception:  # noqa: BLE001
            return None

    def iterate_range(self, key: str, start: int, end: int) -> Iterator[bytes]:
        """按字节区间流式读取：把 Range 交给 MinIO 服务端切片，逐块转发。

        区间超过单请求上限时分段多次请求（播放器 seek 场景的实际区间都很小，
        常规情况一次请求即可）。
        """
        cursor = start
        try:
            while cursor <= end:
                span_end = min(cursor + _RANGE_CHUNK - 1, end)
                response = self._client.get_object(
                    self.bucket, key, offset=cursor, length=span_end - cursor + 1
                )
                try:
                    for piece in response.stream(_RANGE_CHUNK):
                        yield piece
                finally:
                    response.close()
                    response.release_conn()
                cursor = span_end + 1
        except StorageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise StorageError(f"MinIO 区间读取失败（{key}）：{exc}") from exc

    def localize(self, key: str) -> Optional[Path]:
        """按需取回本地（命中缓存直接复用）；对象不存在返回 None。"""
        try:
            return self.download_to(key, self._cache_path(key))
        except (StorageError, ValueError):
            return None

    def delete_prefix(self, prefix: str) -> int:
        """删除整个前缀下的所有对象，并清掉对应的本地缓存子树。

        前缀规范化成以 "/" 结尾再匹配——否则 list_objects("…/t1") 会连
        "…/t10/…" 一起删掉。
        """
        normalized = prefix.strip("/")
        if not normalized:
            return 0
        match_prefix = normalized + "/"
        removed = 0
        try:
            for obj in self._client.list_objects(
                self.bucket, prefix=match_prefix, recursive=True
            ):
                self._client.remove_object(self.bucket, obj.object_name)
                removed += 1
        except Exception:  # noqa: BLE001 - 批量清理失败只记日志，不阻塞删记录
            log.warning("MinIO 前缀删除失败：prefix=%s", match_prefix, exc_info=True)
        shutil.rmtree(self.cache_dir / normalized, ignore_errors=True)
        return removed

    def health(self) -> dict[str, Any]:
        try:
            ok = self._client.bucket_exists(self.bucket)
            return {"driver": self.driver, "ok": bool(ok), "bucket": self.bucket,
                    "endpoint": self.endpoint}
        except Exception as exc:  # noqa: BLE001
            return {"driver": self.driver, "ok": False, "error": str(exc)}

    def clear_cache(self, key: str) -> None:
        self._cache_path(key).unlink(missing_ok=True)


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]
