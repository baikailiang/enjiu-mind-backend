"""存储抽象接口：知识库原文档与底层介质（本地磁盘 / MinIO-S3）解耦。

业务侧只依赖本接口；驱动由 `STORAGE_TYPE` 配置切换（工厂见 __init__.py）。

关键兼容设计——**解析管线必须拿到本地文件路径**（docling / FunASR / ffmpeg
都是本地文件消费者），所以接口以 `download_to(local_path)` 为一等公民：
- Local 驱动：文件本来就在本地，直接返回原路径（零拷贝）；
- MinIO 驱动：下载到本地缓存目录后返回路径（存在即复用，不重复下载）。
下游解析代码因此完全不需要知道存储介质是什么。

对象 key 规范（多租户隔离路径）：
    tenants/{tenant_id}/knowledge_bases/{kb_id}/documents/{task_id}_{safe_name}

解析产物同样走本适配器，key 以 `parsed/` 开头（见 app/services/parsed_store.py），
与上面原文档的命名空间并列，互不覆盖。
"""
from __future__ import annotations

import io
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional


class StorageError(RuntimeError):
    """存储操作失败（业务层转 503 / 任务失败原因，不让服务崩）。"""


class StorageUnavailable(StorageError):
    """驱动不可用：SDK 未安装 / 服务连不上（工厂据此给出人话提示）。"""


@dataclass(frozen=True)
class StoredObject:
    """一次成功写入的结果。"""

    key: str
    size: int
    driver: str


def build_object_key(
    *, tenant_id: int, kb_id: int, task_id: str, filename: str
) -> str:
    """租户隔离的对象 key（同时是 Local 驱动的相对路径）。

    task_id 全局唯一，天然防覆盖；文件名保留可读性（净化后拼在尾部）。
    """
    safe_name = "".join(
        ch if ch.isalnum() or ch in "._-()" else "_" for ch in Path(filename).name
    )[:120] or "file"
    tenant = int(tenant_id or 1)
    return f"tenants/{tenant}/knowledge_bases/{int(kb_id)}/documents/{task_id}_{safe_name}"


class BaseStorage(ABC):
    """统一存储能力面。实现必须可跨请求复用（连接级状态自管）。"""

    #: 驱动标识："local" / "minio"
    driver: str = "base"

    @abstractmethod
    def save_stream(
        self,
        stream: BinaryIO,
        *,
        key: str,
        length: Optional[int] = None,
        content_type: str = "",
    ) -> StoredObject:
        """从二进制流写入（length 未知时驱动自行分块）。"""

    @abstractmethod
    def save_local_file(self, path: Path, *, key: str, content_type: str = "") -> StoredObject:
        """把一个本地文件写入存储（Local 驱动=移动/复制，S3=上传）。"""

    @abstractmethod
    def open(self, key: str) -> BinaryIO:
        """以二进制流打开对象（上下文管理器用法）。"""

    @abstractmethod
    def download_to(self, key: str, dest: Path) -> Path:
        """确保对象在本地可读：Local 直接给原路径，S3 下载到 dest。"""

    @abstractmethod
    def delete(self, key: str) -> bool:
        """删除对象；不存在返回 False，不抛错。"""

    @abstractmethod
    def exists(self, key: str) -> bool:
        """存在性校验。"""

    @abstractmethod
    def stat(self, key: str) -> Optional[dict[str, Any]]:
        """对象元信息 {size}；不存在返回 None。"""

    @abstractmethod
    def iterate_range(self, key: str, start: int, end: int) -> Iterator[bytes]:
        """按字节区间流式读取（音视频 Range 206 的数据源，禁止全量入内存）。"""

    def save_bytes(self, key: str, data: bytes, content_type: str = "") -> StoredObject:
        """小文件写入（快照 HTML / 抓取的页面文本 / 附件）。

        默认实现包一层 save_stream：已知长度走单请求上传，两个驱动零实现即可复用。
        """
        return self.save_stream(
            io.BytesIO(data), key=key, length=len(data), content_type=content_type
        )

    @abstractmethod
    def localize(self, key: str) -> Optional[Path]:
        """确保对象本地可读并返回本地路径；对象不存在返回 None（不抛异常）。

        与 download_to 的区别：download_to 面向「必须拿到」的解析输入（缺失抛错），
        localize 面向「可能不在」的按需读取（对应 HTTP 404 语义），调用方无需 try。
        """

    @abstractmethod
    def delete_prefix(self, prefix: str) -> int:
        """删除整个 key 前缀（目录语义），返回被删对象数；不存在返回 0。

        prefix 会规范化为以 "/" 结尾后再匹配，避免 "…/t1" 误删 "…/t10"。
        """

    def health(self) -> dict[str, Any]:
        return {"driver": self.driver, "ok": True}

    def close(self) -> None:  # 短连接驱动可为空操作
        pass
