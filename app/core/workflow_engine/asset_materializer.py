"""把运行输入里的上传资产物化为 OpenSandbox 内的文件。

运行输入只保存资产描述（`asset://id` / 开始节点产出的描述对象）。执行器在
真正运行代码或脚本之前调用本模块：

1. 按 tenant + workflow 复核资产并读取字节；
2. 生成安全、去重的文件名，写到 `/workspace/inputs/`；
3. 把变量值里的资产描述替换成元数据（含沙箱内 `path`）；
4. 技能脚本额外生成 `/workspace/inputs/manifest.json`。

**文件字节只存在于本模块的返回值里，不进入变量 JSON、payload、日志或运行记录。**
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Optional

from app.core.config import settings
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.sandbox_types import SandboxInputFile
from app.services import workflow_input_service

INPUT_DIR = "/workspace/inputs"
MANIFEST_NAME = "manifest.json"
_ASSET_KINDS = ("document", "image")
_MAX_DEPTH = 10
_MAX_NODES = 2000
_ASSET_REF_RE = re.compile(r"^asset://(\d+)$")
_SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,15}$")


@dataclass
class MaterializedAssets:
    """一次物化的结果：替换后的值 + 待写入沙箱的文件。"""

    value: Any
    files: list[SandboxInputFile] = field(default_factory=list)
    total_bytes: int = 0

    @property
    def file_count(self) -> int:
        return len(self.files)


class _Registry:
    """一次物化内共享的文件表：同一 asset_id 只读一次、只写一次。"""

    def __init__(self, *, reserved_names: tuple[str, ...] = ()) -> None:
        self._by_asset: dict[int, dict[str, Any]] = {}
        self._used_names: set[str] = {name.casefold() for name in reserved_names}
        self.files: list[SandboxInputFile] = []
        self.total_bytes = 0

    def materialize(
        self,
        asset_id: int,
        *,
        expected_kind: Optional[str],
        tenant_id: Optional[int],
        workflow_id: Optional[int],
    ) -> dict[str, Any]:
        existing = self._by_asset.get(asset_id)
        if existing is not None:
            if expected_kind and existing["kind"] != expected_kind:
                raise ClassifiedError(
                    ErrorCode.INPUT_ASSET_INVALID,
                    f"资产 #{asset_id} 是{_kind_label(existing['kind'])}，"
                    f"不能用于{_kind_label(expected_kind)}输入",
                    suggestion="检查节点变量引用与上传入口是否一致。",
                )
            return dict(existing)

        max_files = _positive_setting("WORKFLOW_INPUT_SANDBOX_MAX_FILES", 10)
        if max_files and len(self.files) >= max_files:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"一次最多复制 {max_files} 个文件到沙箱",
                suggestion="减少节点引用的文件数量，或调大 WORKFLOW_INPUT_SANDBOX_MAX_FILES。",
                detail={"limit": max_files},
            )

        try:
            info = workflow_input_service.load_asset(
                asset_id,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
                kind=expected_kind,
            )
        except workflow_input_service.InputAssetError as exc:
            raise ClassifiedError(
                ErrorCode.INPUT_ASSET_INVALID,
                str(exc),
                suggestion=exc.suggestion,
            ) from exc

        max_bytes = _positive_setting("WORKFLOW_INPUT_SANDBOX_MAX_BYTES", 20 * 1024 * 1024)
        if max_bytes and self.total_bytes + info.size_bytes > max_bytes:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"沙箱输入文件总量将超过 {max_bytes // 1024 // 1024}MB",
                suggestion="减少文件数量或压缩文件，或调大 WORKFLOW_INPUT_SANDBOX_MAX_BYTES。",
                detail={"bytes": self.total_bytes + info.size_bytes, "limit": max_bytes},
            )

        try:
            data, info = workflow_input_service.read_asset_bytes(
                asset_id,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
                kind=expected_kind,
            )
        except workflow_input_service.InputAssetError as exc:
            raise ClassifiedError(
                ErrorCode.INPUT_ASSET_INVALID,
                str(exc),
                suggestion=exc.suggestion,
            ) from exc
        except workflow_input_service.InputAssetStorageError as exc:
            raise ClassifiedError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                str(exc),
                suggestion="稍后重试；若持续失败，请联系管理员检查对象存储。",
            ) from exc

        self.total_bytes += len(data)
        if max_bytes and self.total_bytes > max_bytes:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"沙箱输入文件总量超过 {max_bytes // 1024 // 1024}MB",
                suggestion="减少文件数量或压缩文件，或调大 WORKFLOW_INPUT_SANDBOX_MAX_BYTES。",
                detail={"bytes": self.total_bytes, "limit": max_bytes},
            )

        name = self._unique_name(_safe_filename(info.original_name, info.id))
        self.files.append(
            SandboxInputFile(
                name=name,
                data=data,
                asset_id=info.id,
                kind=info.kind,
                content_type=info.content_type,
            )
        )
        meta = {
            "asset_id": info.id,
            "kind": info.kind,
            "name": info.original_name,
            "content_type": info.content_type,
            "size": len(data),
            "path": f"{INPUT_DIR}/{name}",
        }
        self._by_asset[info.id] = meta
        return dict(meta)

    def _unique_name(self, name: str) -> str:
        if name.casefold() not in self._used_names:
            self._used_names.add(name.casefold())
            return name
        dot = name.rfind(".")
        stem, suffix = (name[:dot], name[dot:]) if dot > 0 else (name, "")
        for index in range(2, 10000):
            candidate = f"{stem}_{index}{suffix}"
            if candidate.casefold() not in self._used_names:
                self._used_names.add(candidate.casefold())
                return candidate
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            f"无法为文件生成唯一名称：{name}",
            suggestion="给上传文件改名后重试。",
        )


def _positive_setting(name: str, default: int) -> int:
    try:
        value = int(getattr(settings, name, default) or 0)
    except (TypeError, ValueError):
        return default
    return max(0, value)


def _kind_label(kind: str) -> str:
    return "图片" if kind == "image" else "文档"


def _safe_filename(raw: str, asset_id: int) -> str:
    """生成沙箱内文件名：保留可读性与扩展名，拒绝路径/控制字符。"""
    text = unicodedata.normalize("NFC", str(raw or "")).replace("\\", "/").split("/")[-1]
    text = "".join(ch for ch in text if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip().strip(".")
    text = "".join(ch if (ch.isalnum() or ch in "._-() ") else "_" for ch in text).strip(" .")
    if not text:
        return f"file_{asset_id}"

    suffix = ""
    dot = text.rfind(".")
    if dot > 0 and _SUFFIX_RE.fullmatch(text[dot:]):
        suffix = text[dot:]
        text = text[:dot]
    stem = (text.strip(" .") or f"file_{asset_id}")[: max(1, 120 - len(suffix))]
    return f"{stem}{suffix}"


def _asset_id_of_string(value: str) -> Optional[int]:
    match = _ASSET_REF_RE.match(value.strip())
    return int(match.group(1)) if match else None


def _asset_descriptor(value: dict) -> Optional[tuple[int, Optional[str]]]:
    """识别开始节点产出的规范资产描述（普通对象不误判）。

    至少要有 `kind` 或 `ref: asset://id` 之一；只有一个孤立的 `asset_id`
    字段（常见于用户业务对象）不当作资产。
    """
    kind = str(value.get("kind") or "").strip().lower()
    if kind and kind not in _ASSET_KINDS:
        return None
    raw_ref = value.get("ref")
    ref_id = _asset_id_of_string(raw_ref) if isinstance(raw_ref, str) else None
    raw_id = value.get("asset_id")
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        asset_id = raw_id
    elif isinstance(raw_id, str) and raw_id.strip().isdigit():
        asset_id = int(raw_id.strip())
    else:
        asset_id = 0
    if asset_id <= 0:
        # 允许 {"ref": "asset://12"} 这种只有引用的写法
        if ref_id is not None and ref_id > 0:
            return ref_id, kind or None
        return None
    if not kind and ref_id is None:
        return None
    if ref_id is not None and ref_id != asset_id:
        return None
    return asset_id, kind or None


def has_asset_refs(value: Any) -> bool:
    """值树里是否引用了上传资产（不访问数据库）。"""
    if isinstance(value, str):
        return _asset_id_of_string(value) is not None
    if isinstance(value, dict):
        if _asset_descriptor(value) is not None:
            return True
        return any(has_asset_refs(sub) for sub in value.values())
    if isinstance(value, (list, tuple)):
        return any(has_asset_refs(sub) for sub in value)
    return False


def collect_asset_ids(value: Any) -> set[int]:
    """收集值树里引用的上传资产 id（不访问数据库）。

    与物化时识别资产的口径一致：只认 `asset://<id>` 和带 `kind`/`ref` 的结构化
    描述，避免把业务对象里普通的 `asset_id` 误判成文件。超过深度/节点上限时
    抛 ValueError，由运行侧标记为“数据范围未知”，不能静默当成没有文件。
    """
    found: set[int] = set()
    counter = [0]

    def walk(cur: Any, depth: int) -> None:
        counter[0] += 1
        if counter[0] > _MAX_NODES or depth > _MAX_DEPTH:
            raise ValueError("运行输入结构过大，无法完整扫描文件引用")
        if isinstance(cur, str):
            asset_id = _asset_id_of_string(cur)
            if asset_id is not None:
                found.add(asset_id)
            return
        if isinstance(cur, dict):
            descriptor = _asset_descriptor(cur)
            if descriptor is not None:
                found.add(descriptor[0])
                return
            for sub in cur.values():
                walk(sub, depth + 1)
            return
        if isinstance(cur, (list, tuple)):
            for sub in cur:
                walk(sub, depth + 1)

    walk(value, 0)
    return found


def _walk(
    value: Any,
    registry: _Registry,
    *,
    tenant_id: Optional[int],
    workflow_id: Optional[int],
    depth: int,
    counter: list[int],
) -> Any:
    counter[0] += 1
    if counter[0] > _MAX_NODES:
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            "节点变量结构过大，无法为文件输入生成沙箱路径",
            suggestion="减少嵌套层级或变量数量后重试。",
        )
    if depth > _MAX_DEPTH:
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            "节点变量嵌套过深，无法为文件输入生成沙箱路径",
            suggestion="减少对象/数组嵌套层级后重试。",
        )

    if isinstance(value, str):
        asset_id = _asset_id_of_string(value)
        if asset_id is None:
            return value
        return registry.materialize(
            asset_id,
            expected_kind=None,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
        )
    if isinstance(value, dict):
        descriptor = _asset_descriptor(value)
        if descriptor is not None:
            asset_id, expected_kind = descriptor
            return registry.materialize(
                asset_id,
                expected_kind=expected_kind,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
            )
        return {
            key: _walk(
                sub,
                registry,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
                depth=depth + 1,
                counter=counter,
            )
            for key, sub in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _walk(
                sub,
                registry,
                tenant_id=tenant_id,
                workflow_id=workflow_id,
                depth=depth + 1,
                counter=counter,
            )
            for sub in value
        ]
    return value


def materialize_code_variables(
    variables: dict[str, Any],
    *,
    tenant_id: Optional[int],
    workflow_id: Optional[int],
) -> MaterializedAssets:
    """代码节点的 `variables`：资产替换为元数据，文件准备写入沙箱。"""
    registry = _Registry()
    value = _walk(
        variables,
        registry,
        tenant_id=tenant_id,
        workflow_id=workflow_id,
        depth=0,
        counter=[0],
    )
    return MaterializedAssets(value=value, files=registry.files, total_bytes=registry.total_bytes)


def materialize_named_inputs(
    file_inputs: Any,
    *,
    tenant_id: Optional[int],
    workflow_id: Optional[int],
) -> MaterializedAssets:
    """技能脚本的 `file_inputs`：生成 manifest（name -> 元数据）。"""
    if not isinstance(file_inputs, list):
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            "技能脚本的 file_inputs 必须是 [{name, value}] 数组",
            suggestion="在节点面板中重新添加文件输入。",
        )
    registry = _Registry(reserved_names=(MANIFEST_NAME,))
    manifest: dict[str, Any] = {}
    counter = [0]
    for item in file_inputs:
        if not isinstance(item, dict):
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                "技能脚本的文件输入项必须是 {name, value} 对象",
                suggestion="在节点面板中重新添加文件输入。",
            )
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 64 or any(ord(ch) < 0x20 for ch in name):
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"文件输入名称非法：{name!r}",
                suggestion="名称需为 1~64 个字符，且不能包含控制字符。",
            )
        if name in manifest:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"文件输入名称重复：{name}",
                suggestion="每个文件输入使用不同的名称。",
            )
        manifest[name] = _walk(
            item.get("value"),
            registry,
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            depth=0,
            counter=counter,
        )
    return MaterializedAssets(value=manifest, files=registry.files, total_bytes=registry.total_bytes)
