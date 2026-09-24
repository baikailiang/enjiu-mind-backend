"""存储适配器包出口与工厂。

`get_storage()` 是业务层拿存储实例的唯一入口：
- `STORAGE_TYPE=local`（默认）：LocalStorage，零外部依赖，开发环境开箱即用；
- `STORAGE_TYPE=minio`：MinioStorage，惰性创建；SDK 未装 / 服务不可达时
  抛 StorageUnavailable（调用方转 503 / 任务失败原因），**服务本身不崩**。

进程内单例（API 与 worker 各持一份；Local 是纯文件操作，Minio 客户端
自带连接池），`reset_storage()` 供测试与配置热切换。
"""
from __future__ import annotations

import logging
import threading
from typing import Optional

from app.core.config import settings
from app.services.storage.base import (
    BaseStorage,
    StorageError,
    StorageUnavailable,
    StoredObject,
    build_object_key,
)
from app.services.storage.local import LocalStorage

log = logging.getLogger(__name__)

__all__ = [
    "BaseStorage",
    "StorageError",
    "StorageUnavailable",
    "StoredObject",
    "build_object_key",
    "get_storage",
    "reset_storage",
    "storage_status",
]

_storage: Optional[BaseStorage] = None
_lock = threading.Lock()


def get_storage() -> BaseStorage:
    """取当前进程激活的存储驱动（按 STORAGE_TYPE 实例化，单例缓存）。"""
    global _storage
    if _storage is not None:
        return _storage
    with _lock:
        if _storage is not None:
            return _storage
        kind = settings.STORAGE_TYPE.strip().lower()
        if kind == "minio":
            from app.services.storage.minio_s3 import MinioStorage

            _storage = MinioStorage()
            log.info("存储驱动：MinIO（endpoint=%s bucket=%s）",
                     settings.STORAGE_MINIO_ENDPOINT, settings.STORAGE_MINIO_BUCKET)
        elif kind == "local":
            _storage = LocalStorage()
        else:
            log.warning(
                "未知 STORAGE_TYPE=%r（可选 local / minio），回落本地存储",
                settings.STORAGE_TYPE,
            )
            _storage = LocalStorage()
        return _storage


def reset_storage() -> None:
    """丢弃缓存实例（测试 / 切换配置后重建）。"""
    global _storage
    with _lock:
        if _storage is not None:
            try:
                _storage.close()
            except Exception:  # noqa: BLE001
                log.debug("存储实例关闭失败", exc_info=True)
        _storage = None


def storage_status() -> dict:
    """当前存储驱动状态（调试接口用）。"""
    store = get_storage()
    return {"configured_type": settings.STORAGE_TYPE, **store.health()}
