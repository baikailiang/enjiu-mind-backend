"""本地磁盘驱动（默认）：零依赖、开发与单机部署即用。

对象 key 即相对路径，物理落地在 `STORAGE_LOCAL_ROOT`（默认沿用 UPLOAD_DIR，
存量 `uploads/kb_{id}/...` 布局不受影响；新写入按租户规范路径存放）。
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional

from app.core.config import settings
from app.services.storage.base import BaseStorage, StoredObject

# 分块读写大小：与上传端点既有口径一致（1MB）
_IO_CHUNK = 1024 * 1024


class LocalStorage(BaseStorage):
    driver = "local"

    def __init__(self, root: Optional[str | Path] = None):
        raw = Path(root or settings.STORAGE_LOCAL_ROOT or settings.UPLOAD_DIR)
        self.root = raw if raw.is_absolute() else _project_root() / raw
        self.root.mkdir(parents=True, exist_ok=True)

    # ── 路径 ──────────────────────────────────────────────────────────────

    def local_path(self, key: str) -> Path:
        """key -> 绝对路径。key 越界（../ 与根前缀）直接拒绝。

        注意 Windows 的 pathlib 把 "/x" 当「带根的相对路径」而非 absolute，
        必须额外拒绝以分隔符开头的 key，否则会被拼进根目录。
        """
        path = Path(key)
        if path.is_absolute() or ".." in path.parts or key.startswith(("/", "\\")):
            raise ValueError(f"非法的存储 key：{key!r}")
        return self.root / path

    # ── 写入 ──────────────────────────────────────────────────────────────

    def save_stream(
        self,
        stream: BinaryIO,
        *,
        key: str,
        length: Optional[int] = None,
        content_type: str = "",
    ) -> StoredObject:
        target = self.local_path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        size = 0
        with open(target, "wb") as out:
            while True:
                piece = stream.read(_IO_CHUNK)
                if not piece:
                    break
                out.write(piece)
                size += len(piece)
        return StoredObject(key=key, size=size, driver=self.driver)

    def save_local_file(self, path: Path, *, key: str, content_type: str = "") -> StoredObject:
        target = self.local_path(key)
        if target.resolve() == path.resolve():
            return StoredObject(key=key, size=path.stat().st_size, driver=self.driver)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        return StoredObject(key=key, size=target.stat().st_size, driver=self.driver)

    # ── 读取 ──────────────────────────────────────────────────────────────

    def open(self, key: str) -> BinaryIO:
        path = self.local_path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        return open(path, "rb")

    def download_to(self, key: str, dest: Path) -> Path:
        """本地驱动零拷贝：文件已在本机，直接返回原路径（忽略 dest）。"""
        path = self.local_path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        return path

    def delete(self, key: str) -> bool:
        path = self.local_path(key)
        if path.is_file():
            path.unlink()
            return True
        return False

    def exists(self, key: str) -> bool:
        try:
            return self.local_path(key).is_file()
        except ValueError:
            return False

    def stat(self, key: str) -> Optional[dict[str, Any]]:
        try:
            path = self.local_path(key)
        except ValueError:
            return None
        if not path.is_file():
            return None
        return {"size": path.stat().st_size}

    def iterate_range(self, key: str, start: int, end: int) -> Iterator[bytes]:
        path = self.local_path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        remaining = end - start + 1
        with open(path, "rb") as handle:
            handle.seek(start)
            while remaining > 0:
                piece = handle.read(min(_IO_CHUNK, remaining))
                if not piece:
                    break
                remaining -= len(piece)
                yield piece

    def health(self) -> dict[str, Any]:
        writable = True
        try:
            probe = self.root / ".storage_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except OSError:
            writable = False
        return {"driver": self.driver, "ok": writable, "root": str(self.root)}


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]
