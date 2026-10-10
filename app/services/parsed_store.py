"""解析产物存储门面：`parsed/` 命名空间的唯一入口。

历史上解析产物直接落在本地 `parsed/`（`settings.PARSED_DIR`），绕过存储适配器。
现在统一改走 `app/services/storage`（local / minio 可切换），本模块是**唯一**知道
「key 长什么样、临时目录怎么来」的地方：

- 业务侧只认识 key 字符串（如 `parsed/kb_7/t1/content.md`），不认识驱动；
- 解析管线（docling / FunASR / ffmpeg）只认本地 Path，所以解析期间发一个
  **一次性本地工作目录**，产物落齐后 `upload_dir` 整目录递归上传，再删本地。

key 一律用 "/" 拼接，**禁止 `str(Path(...))`**——Windows 下 Path 会产出反斜杠，
对象名与本地路径会对不上。key 布局刻意与既有本地相对布局一致（`parsed/kb_{kb}/...`、
`parsed/url_{sid}/...`），把改动压到最小；将来要加租户前缀，只需改本文件的构造函数。

与「原文档」的 key 命名空间（`tenants/{tid}/knowledge_bases/{kb}/documents/...`）
并列，互不覆盖。
"""
from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path
from typing import BinaryIO, Optional
from uuid import uuid4

from app.core.config import settings
from app.services.storage import get_storage

log = logging.getLogger(__name__)

#: 解析产物 key 的一级前缀
PARSED_PREFIX = "parsed"


# ── key 构造（一律 "/" 拼接） ─────────────────────────────────────────────


def _norm(prefix: str) -> str:
    return (prefix or "").replace("\\", "/").strip("/")


def is_parsed_key(value: Optional[str]) -> bool:
    """判断一个库里存的字符串是不是「解析产物 key」。

    两条排除规则，都是为了让**存量数据**继续走本地兜底分支：

    - 含 Windows 盘符的绝对路径（`D:\\...\\parsed\\...`）；
    - **含反斜杠**：key 约定一律用 "/" 拼接（见模块说明，禁止 `str(Path)`），
      所以带 `\\` 的必然是本地相对路径。

    ⚠️ **不能先把反斜杠归一化再判前缀**：存量任务的 `markdown_path` /
    `image_paths` / `output_dir` 长这样 —— `parsed\\kb_2\\<task_id>\\content.md`，
    归一化后会命中 `parsed/` 前缀被误判成对象 key，读取全部落到对象存储；
    而文件其实躺在本地 `parsed/` 下，结果是「明明在，却读不到」
    （连 `_conventional_markdown_paths` 的兜底候选也会一起被误判）。
    """
    if not value:
        return False
    text = str(value)
    if "\\" in text:
        return False
    if text.startswith("/") or ":" in text.split("/", 1)[0]:
        return False
    return text == PARSED_PREFIX or text.startswith(PARSED_PREFIX + "/")


def task_prefix(*, kb_id: int, task_id: str) -> str:
    """文档 / 图片 / 音视频任务的产物前缀。"""
    return f"{PARSED_PREFIX}/kb_{int(kb_id)}/{task_id}"


def url_task_prefix(source_id: int, task_id: str) -> str:
    """URL 页面或附件任务的产物前缀。"""
    return f"{PARSED_PREFIX}/url_{int(source_id)}/{task_id}"


def url_parent_prefix(source_id: int, parent_task_id: str) -> str:
    """URL 批次父任务的前缀（占位，通常没有实体文件）。"""
    return f"{PARSED_PREFIX}/url_{int(source_id)}/parent_{parent_task_id}"


def snapshot_prefix(source_id: int) -> str:
    return f"{PARSED_PREFIX}/url_{int(source_id)}/snapshots"


def snapshot_key(source_id: int, content_hash: str) -> str:
    return f"{snapshot_prefix(source_id)}/{content_hash}.html"


# ── 本地临时工作目录 ──────────────────────────────────────────────────────


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _work_root() -> Path:
    raw = (settings.PARSED_WORK_ROOT or "").strip()
    if raw:
        root = Path(raw)
        if not root.is_absolute():
            root = _project_root() / root
    else:
        root = Path(tempfile.gettempdir()) / "enjiu-mind-parsed"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _assert_work_root_safe(root: Path) -> None:
    """工作根不能落在本地存储根之内。

    Local 驱动下 `save_local_file` 遇到「目标 == 源」是零拷贝，紧接着的
    `remove_work_dir` 会把刚"上传"的产物删掉——配置写错时必须当场报错，而不是静默丢数据。
    """
    from app.services.storage.local import LocalStorage

    store = get_storage()
    if not isinstance(store, LocalStorage):
        return
    try:
        store_root = store.root.resolve()
        resolved = root.resolve()
    except OSError:  # pragma: no cover - 路径异常时交给后续写入报错
        return
    if resolved == store_root or store_root in resolved.parents:
        raise RuntimeError(
            f"PARSED_WORK_ROOT（{resolved}）不能位于本地存储根（{store_root}）之内，"
            "否则产物上传后会立刻被清理掉"
        )


def new_work_dir(prefix: str) -> Path:
    """建一个一次性本地工作目录；调用方负责在 `finally` 里删掉它。"""
    root = _work_root()
    _assert_work_root_safe(root)
    tag = _norm(prefix).rsplit("/", 1)[-1] or "task"
    tag = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in tag)[:48]
    work = root / f"{tag}-{uuid4().hex[:12]}"
    work.mkdir(parents=True, exist_ok=False)
    return work


def remove_work_dir(path: Optional[Path]) -> None:
    if path:
        shutil.rmtree(path, ignore_errors=True)


# ── 写入 ──────────────────────────────────────────────────────────────────


def upload_dir(local_dir: Path, *, prefix: str) -> list[str]:
    """把本地目录**递归**上传到 prefix 下（保留相对布局），返回写入的 key 列表。

    必须整目录上传而不是按已知文件清单上传：视频抽帧在 `frames/` 子目录里，
    按清单会上漏。
    中途失败先 `delete_prefix` 回滚再原样抛出——不留半套产物。
    """
    store = get_storage()
    base = _norm(prefix)
    keys: list[str] = []
    try:
        for path in sorted(local_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(local_dir).as_posix()
            key = f"{base}/{rel}"
            store.save_local_file(path, key=key)
            keys.append(key)
    except Exception:
        if keys:
            try:
                store.delete_prefix(base)
            except Exception:  # noqa: BLE001 - 回滚失败只记日志，保留原始异常
                log.warning("解析产物回滚失败：prefix=%s", base, exc_info=True)
        raise
    return keys


def key_for(prefix: str, relative: str | Path) -> str:
    """prefix 下的一个相对路径 → 对象 key（一律 "/" 分隔，禁止走 str(Path)）。

    供上传后把解析结果里的本地路径改写为 key；`Path(...).as_posix()` 会把
    Windows 的反斜杠统一成正斜杠，与本模块的 key 约定一致。
    """
    return f"{_norm(prefix)}/{Path(relative).as_posix().lstrip('/')}"


def write_bytes(key: str, data: bytes, content_type: str = "") -> str:
    get_storage().save_bytes(key, data, content_type=content_type)
    return key


def write_text(key: str, text: str, content_type: str = "text/plain; charset=utf-8") -> str:
    return write_bytes(key, text.encode("utf-8"), content_type=content_type)


# ── 读取 ──────────────────────────────────────────────────────────────────


def localize(key: str) -> Optional[Path]:
    """按需取回本地可读路径；对象不存在返回 None（对应 404 语义，不抛异常）。"""
    if not key:
        return None
    try:
        return get_storage().localize(key)
    except Exception:  # noqa: BLE001 - 驱动故障按「取不到」处理
        log.warning("解析产物取回失败：key=%s", key, exc_info=True)
        return None


def exists(key: str) -> bool:
    if not key:
        return False
    try:
        return get_storage().exists(key)
    except Exception:  # noqa: BLE001
        return False


def open(key: str) -> BinaryIO:  # noqa: A001 - 与内置 open 同名，语义一致
    return get_storage().open(key)


def stat(key: str) -> Optional[dict]:
    if not key:
        return None
    try:
        return get_storage().stat(key)
    except Exception:  # noqa: BLE001
        return None


# ── 清理 ──────────────────────────────────────────────────────────────────


def delete_prefix(prefix: str) -> int:
    base = _norm(prefix)
    if not base:
        return 0
    return get_storage().delete_prefix(base)


def delete(key: str) -> bool:
    if not key:
        return False
    return get_storage().delete(key)