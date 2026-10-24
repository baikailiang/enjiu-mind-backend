"""技能包内的工具集：列文件 / 读文件 / 在沙箱里跑脚本。

形态对齐 pi 的 `defineTool()`：每个工具 = 名字 + 描述 + JSON Schema + exec。
pi 自带的 `bash` 是「以进程权限跑宿主 shell」（官方文档明确写了没有内置沙箱），
这里换成 OpenSandbox 里的脚本执行 —— 语义一样（模型自己决定跑什么），
但每次执行都在无网络、无宿主挂载的一次性沙箱里。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable, Optional

from app.core.config import settings
from app.core.workflow_engine import input_understanding
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.sandbox_types import SandboxInputFile
from app.services import sandbox_service

#: 单次读文件的上限（技能包里可能有 10MB 的附件，不能整个塞进上下文）
MAX_READ_BYTES = 256 * 1024
#: 单条工具结果回灌给模型的最大字符数（超出部分截断并标注）
MAX_RESULT_CHARS = 20_000
#: 单次脚本执行的默认上限（还会被剩余预算钳制）
MAX_SCRIPT_TIMEOUT = 60.0
#: 脚本参数限制：与既有 script 模式同口径
MAX_ARG_COUNT = 32
MAX_ARG_LENGTH = 500
#: 单次 stdin 上限
MAX_STDIN_BYTES = 64 * 1024

_TEXT_EXTS = frozenset({
    ".md", ".markdown", ".txt", ".json", ".jsonl", ".csv", ".tsv",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".log",
    ".py", ".js", ".mjs", ".cjs", ".sh", ".bash", ".sql", ".xml", ".html", ".css",
})
_DOC_EXTS = frozenset({".pdf", ".docx"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
#: 文档解析 / 视觉描述单次允许占用的最长时间（还会被 Agent 剩余预算钳制）
_UNDERSTANDING_TIMEOUT = 120.0

_SESSION_FACTORY = Callable[[], Any]  # 返回 async 上下文管理器


@dataclass
class ToolOutcome:
    payload: dict[str, Any]
    ok: bool = True


def _suffix(path: str) -> str:
    return PurePosixPath(path).suffix.lower()


def is_script_path(path: str) -> bool:
    return _suffix(path) in sandbox_service._SCRIPT_INTERPRETERS


def file_kind(path: str) -> str:
    if is_script_path(path):
        return "script"
    return "text" if _suffix(path) in _TEXT_EXTS else "binary"


def _truncate(text: str, limit: int = MAX_RESULT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n...[已截断]", True


LIST_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "list_skill_files",
        "description": (
            "列出技能包内的全部文件（路径、字节数、类型）。"
            "不确定有哪些脚本或参考资料时先调用它。"
        ),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}

READ_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_skill_file",
        "description": "读取技能包内某个文本文件的完整内容（单文件最大 256KB，超出截断）。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "技能包内的相对路径，如 SKILL.md、references/guide.md",
                }
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}

RUN_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "run_skill_script",
        "description": (
            "在隔离沙箱里执行技能包内的一个脚本，返回退出码、stdout、stderr。"
            "沙箱没有网络，请勿尝试安装依赖或访问外部服务。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "技能包内的脚本相对路径，支持 .py / .js / .sh",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "命令行参数（可选），按 argv 直接传入，不经过 shell 解析",
                },
                "stdin": {
                    "type": "string",
                    "description": "标准输入内容（可选）",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}

INPUT_LIST_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "list_input_files",
        "description": (
            "列出本次节点收到的人上传文件（名称、沙箱路径、类型、大小、可读方式）。"
            "不确定有哪些上传文件时先调用它。"
        ),
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}

INPUT_READ_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_input_file",
        "description": (
            "读取本次节点收到的人上传文件。文本直接返回；PDF/DOCX 自动提取正文；"
            "图片调用模型中心已配置的视觉模型生成描述。只支持清单中的文件。"
            "若未配置视觉模型，会返回可读错误，不要反复重试。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "文件输入的名称，如 doc；与 path 二选一",
                },
                "path": {
                    "type": "string",
                    "description": "文件在沙箱内的路径，如 /workspace/inputs/a.pdf；与 name 二选一",
                },
            },
            "additionalProperties": False,
        },
    },
}


def input_read_mode(meta: dict[str, Any]) -> str:
    """文件在 Agent 里怎么读：text / document / image / unsupported。"""
    path = str(meta.get("path") or "")
    content_type = str(meta.get("content_type") or "").split(";")[0].strip().lower()
    suffix = _suffix(path)
    if content_type.startswith("image/") or suffix in _IMAGE_EXTS:
        return "image"
    if suffix in _DOC_EXTS:
        return "document"
    if suffix in _TEXT_EXTS:
        return "text"
    return "unsupported"


def input_manifest_entries(manifest: Any) -> list[tuple[str, dict[str, Any]]]:
    """把 manifest（可能含数组/嵌套）拍平成 `[(name, meta)]`。"""
    entries: list[tuple[str, dict[str, Any]]] = []

    def walk(name: str, value: Any) -> None:
        if isinstance(value, dict):
            if value.get("path") and value.get("kind"):
                entries.append((name, value))
                return
            for key, sub in value.items():
                walk(f"{name}.{key}" if name else str(key), sub)
        elif isinstance(value, list):
            for index, sub in enumerate(value):
                walk(f"{name}[{index}]", sub)

    if isinstance(manifest, dict):
        for key, value in manifest.items():
            walk(str(key), value)
    return entries


class SkillToolbox:
    """一个节点的工具执行器：共享一份技能包文件与（懒创建的）沙箱会话。"""

    def __init__(
        self,
        files: dict[str, bytes],
        *,
        scripts_enabled: bool,
        session_factory: Optional[_SESSION_FACTORY],
        deadline: float,
        emit_log: Optional[Callable[..., None]] = None,
        max_script_timeout: float = MAX_SCRIPT_TIMEOUT,
        input_files: Optional[list[SandboxInputFile]] = None,
        input_manifest: Optional[dict[str, Any]] = None,
        tenant_id: Optional[int] = None,
    ) -> None:
        self.files = files
        self.scripts_enabled = scripts_enabled
        self._session_factory = session_factory
        self._session_cm: Any = None
        self._session: Any = None
        self.deadline = deadline
        self.emit_log = emit_log or (lambda *args, **kwargs: None)
        self.max_script_timeout = max_script_timeout
        self.input_files = list(input_files or [])
        self.input_manifest = dict(input_manifest or {})
        self.tenant_id = tenant_id
        self._input_entries = input_manifest_entries(self.input_manifest)
        self._input_by_name = {name: (name, meta) for name, meta in self._input_entries}
        self._input_by_path = {
            str(meta.get("path") or ""): (name, meta)
            for name, meta in self._input_entries
        }
        self._input_data = {
            f"/workspace/inputs/{item.name}": item.data for item in self.input_files
        }

    # ── 工具清单 ──────────────────────────────────────────────────────

    @property
    def scripts(self) -> list[str]:
        return sorted(path for path in self.files if is_script_path(path))

    @property
    def sandbox_id(self) -> Optional[str]:
        """已创建的沙箱 id（没跑过脚本时为 None）。"""
        return getattr(self._session, "sandbox_id", None) if self._session else None

    @property
    def run_script_available(self) -> bool:
        return bool(self.scripts_enabled and self.scripts)

    def definitions(self) -> list[dict[str, Any]]:
        tools = [LIST_TOOL, READ_TOOL]
        if self._input_entries:
            tools.extend([INPUT_LIST_TOOL, INPUT_READ_TOOL])
        if self.run_script_available:
            tools.append(RUN_TOOL)
        return tools

    # ── 执行 ──────────────────────────────────────────────────────────

    async def execute(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if name == "list_skill_files":
            return self._list_files()
        if name == "read_skill_file":
            return self._read_file(arguments)
        if name == "list_input_files":
            return self._list_inputs()
        if name == "read_input_file":
            return await self._read_input(arguments)
        if name == "run_skill_script":
            return await self._run_script(arguments)
        return ToolOutcome({"error": f"未知工具：{name}"}, ok=False)

    def _list_files(self) -> ToolOutcome:
        entries = []
        for path in sorted(self.files):
            data = self.files[path]
            entries.append(
                {
                    "path": path,
                    "bytes": len(data or b""),
                    "kind": file_kind(path),
                    "executable": is_script_path(path) and self.scripts_enabled,
                }
            )
        return ToolOutcome(
            {
                "files": entries,
                "count": len(entries),
                "scripts": self.scripts,
                "scripts_enabled": self.scripts_enabled,
            }
        )

    def _read_file(self, arguments: dict[str, Any]) -> ToolOutcome:
        raw_path = str(arguments.get("path") or "").strip()
        if not raw_path:
            return ToolOutcome({"error": "path 不能为空"}, ok=False)
        try:
            path = sandbox_service._safe_relative_path(raw_path)  # noqa: SLF001
        except ClassifiedError as exc:
            return ToolOutcome({"error": exc.message}, ok=False)
        if path not in self.files:
            return ToolOutcome(
                {"error": f"技能包里没有这个文件：{path}", "available": sorted(self.files)[:50]},
                ok=False,
            )
        if _suffix(path) not in _TEXT_EXTS:
            return ToolOutcome(
                {"error": f"只能读取文本文件：{path}（当前类型 {_suffix(path) or '无后缀'}）"},
                ok=False,
            )
        data = self.files[path] or b""
        if len(data) > MAX_READ_BYTES:
            return ToolOutcome(
                {
                    "error": (
                        f"文件过大：{path}（{len(data)} 字节，上限 {MAX_READ_BYTES}）。"
                        "请改用脚本处理，或只读其中的片段。"
                    )
                },
                ok=False,
            )
        text, truncated = _truncate(data.decode("utf-8", errors="replace"))
        return ToolOutcome({"path": path, "bytes": len(data), "content": text, "truncated": truncated})

    def _list_inputs(self) -> ToolOutcome:
        entries = []
        for name, meta in self._input_entries:
            entries.append(
                {
                    "name": name,
                    "path": meta.get("path"),
                    "kind": meta.get("kind"),
                    "content_type": meta.get("content_type"),
                    "size": meta.get("size"),
                    "read_mode": input_read_mode(meta),
                }
            )
        return ToolOutcome({"files": entries, "count": len(entries)})

    def _resolve_input(
        self, arguments: dict[str, Any]
    ) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[bytes], Optional[str]]:
        raw_name = str(arguments.get("name") or "").strip()
        raw_path = str(arguments.get("path") or "").strip()
        if not raw_name and not raw_path:
            return None, None, None, "name 或 path 至少填一个"
        by_name = self._input_by_name.get(raw_name) if raw_name else None
        by_path = self._input_by_path.get(raw_path) if raw_path else None
        if raw_name and by_name is None:
            return None, None, None, f"没有这个上传文件：{raw_name}"
        if raw_path and by_path is None:
            return None, None, None, f"没有这个上传文件路径：{raw_path}"
        if by_name is not None and by_path is not None and by_name[1] is not by_path[1]:
            return None, None, None, "name 与 path 指向的不是同一个文件"
        name, meta = by_name or by_path  # type: ignore[misc]
        path = str(meta.get("path") or "")
        data = self._input_data.get(path)
        if data is None:
            return None, None, None, f"文件内容不可用：{path}（请重新上传）"
        return name, meta, data, None

    async def _read_input(self, arguments: dict[str, Any]) -> ToolOutcome:
        name, meta, data, error = self._resolve_input(arguments)
        if error:
            return ToolOutcome(
                {"error": error, "available": [item[0] for item in self._input_entries][:50]},
                ok=False,
            )
        assert name is not None and meta is not None and data is not None
        path = str(meta.get("path") or "")
        mode = input_read_mode(meta)
        base = {
            "name": name,
            "path": path,
            "kind": meta.get("kind"),
            "content_type": meta.get("content_type"),
            "size": len(data),
        }

        if mode == "text":
            if len(data) > MAX_READ_BYTES:
                return ToolOutcome(
                    {
                        **base,
                        "error": (
                            f"文件过大：{len(data)} 字节（文本直读上限 {MAX_READ_BYTES}）。"
                            "请改用 run_skill_script 处理，或只读取片段。"
                        ),
                    },
                    ok=False,
                )
            text, truncated = _truncate(data.decode("utf-8", errors="replace"))
            return ToolOutcome({**base, "method": "text", "content": text, "truncated": truncated})

        remaining = self.deadline - time.monotonic()
        if remaining <= 1.0:
            return ToolOutcome(
                {**base, "error": "Agent 总预算已用完，来不及读取这个文件"},
                ok=False,
            )
        timeout = max(1.0, min(_UNDERSTANDING_TIMEOUT, remaining - 0.5))

        if mode == "document":
            try:
                text = await asyncio.wait_for(
                    asyncio.to_thread(
                        input_understanding.extract_document_text, data, _suffix(path)
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                return ToolOutcome(
                    {
                        **base,
                        "error": f"文档解析超时（{timeout:g}s）",
                        "suggestion": "增大节点超时，或让技能脚本处理该文档。",
                    },
                    ok=False,
                )
            except input_understanding.InputUnderstandingError as exc:
                return ToolOutcome(
                    {**base, "error": str(exc), "suggestion": exc.suggestion},
                    ok=False,
                )
            except Exception as exc:  # noqa: BLE001 - 解析失败回灌给模型，不炸节点
                return ToolOutcome(
                    {
                        **base,
                        "error": f"文档解析失败：{str(exc)[:300]}",
                        "suggestion": "确认文档未损坏；必要时改用 TXT/MD 或技能脚本。",
                    },
                    ok=False,
                )
            text = str(text or "").strip()
            if not text:
                return ToolOutcome(
                    {**base, "error": "文档没有提取到文本（可能是扫描件或空文档）"},
                    ok=False,
                )
            content, truncated = _truncate(text)
            return ToolOutcome(
                {**base, "method": "document_text", "content": content, "truncated": truncated}
            )

        if mode == "image":
            try:
                description, model_name = await asyncio.wait_for(
                    asyncio.to_thread(
                        input_understanding.describe_image,
                        data,
                        str(meta.get("content_type") or ""),
                        tenant_id=self.tenant_id,
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                return ToolOutcome(
                    {
                        **base,
                        "error": f"视觉模型调用超时（{timeout:g}s）",
                        "suggestion": "稍后重试，或让技能脚本处理图片。",
                    },
                    ok=False,
                )
            except input_understanding.InputUnderstandingError as exc:
                return ToolOutcome(
                    {**base, "error": str(exc), "suggestion": exc.suggestion},
                    ok=False,
                )
            except Exception as exc:  # noqa: BLE001
                return ToolOutcome(
                    {
                        **base,
                        "error": f"图片理解失败：{str(exc)[:300]}",
                        "suggestion": "检查视觉模型配置，或让技能脚本处理图片。",
                    },
                    ok=False,
                )
            content, truncated = _truncate(description)
            return ToolOutcome(
                {
                    **base,
                    "method": "vlm_description",
                    "model": model_name,
                    "content": content,
                    "truncated": truncated,
                }
            )

        return ToolOutcome(
            {
                **base,
                "error": f"该文件类型暂不能直接读取：{_suffix(path) or meta.get('content_type') or '未知'}",
                "suggestion": "请让技能脚本处理该文件（需开启脚本执行）。",
            },
            ok=False,
        )

    async def _run_script(self, arguments: dict[str, Any]) -> ToolOutcome:
        if not self.run_script_available:
            return ToolOutcome(
                {
                    "error": (
                        "该技能包没有可执行的脚本（或脚本开关未开启），只能读文件。"
                        if not self.scripts
                        else "该技能包的脚本开关未开启，只能读文件。"
                    )
                },
                ok=False,
            )
        raw_path = str(arguments.get("path") or "").strip()
        if not raw_path:
            return ToolOutcome({"error": "path 不能为空"}, ok=False)
        try:
            path = sandbox_service._safe_relative_path(raw_path)  # noqa: SLF001
            normalized, interpreter = sandbox_service.validate_script_files(self.files, path)
        except ClassifiedError as exc:
            return ToolOutcome({"error": exc.message, "scripts": self.scripts}, ok=False)

        args, arg_error = self._normalize_args(arguments.get("args"))
        if arg_error:
            return ToolOutcome({"error": arg_error}, ok=False)
        stdin_value = arguments.get("stdin")
        stdin_text: Optional[str] = None
        if stdin_value is not None:
            stdin_text = str(stdin_value)
            if len(stdin_text.encode("utf-8")) > MAX_STDIN_BYTES:
                return ToolOutcome(
                    {"error": f"stdin 过大（上限 {MAX_STDIN_BYTES} 字节），请改用文件或缩短输入"},
                    ok=False,
                )

        remaining = self.deadline - time.monotonic()
        if remaining <= 1.0:
            raise ClassifiedError(
                ErrorCode.NODE_TIMEOUT,
                "Agent 执行已用完节点总预算，脚本未再执行",
                suggestion="增大节点「超时」，或减少轮次/缩短输入。",
            )
        timeout = max(1.0, min(self.max_script_timeout, remaining - 0.5))

        session = await self._ensure_session()
        workspace_path = f"/workspace/{normalized}"
        if stdin_text is None:
            command = [interpreter, workspace_path, *args]
        else:
            # 与 script 模式同一条固定 shell 片段：只做 stdin 重定向，脚本路径与
            # 参数都以位置参数传入，不做字符串插值（防命令注入）。
            command = [
                "sh",
                "-c",
                'script="$1"; shift; exec "$0" "$script" "$@" < /workspace/.enjiu_input',
                interpreter,
                workspace_path,
                *args,
            ]
        result = await session.run(command, timeout=timeout, stdin=stdin_text)
        stdout, truncated_out = _truncate(result.stdout)
        stderr, truncated_err = _truncate(result.stderr)
        payload = {
            "path": normalized,
            "exit_code": result.exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_ms": result.duration_ms,
            "truncated": bool(result.truncated or truncated_out or truncated_err),
        }
        ok = result.exit_code == 0 and not result.error_name
        return ToolOutcome(payload, ok=ok)

    def _normalize_args(self, raw: Any) -> tuple[list[str], Optional[str]]:
        if raw is None:
            return [], None
        if isinstance(raw, str):
            return [], "args 必须是字符串数组（不要传一段 shell 命令）"
        if not isinstance(raw, list):
            return [], "args 必须是字符串数组"
        if len(raw) > MAX_ARG_COUNT:
            return [], f"参数过多（最多 {MAX_ARG_COUNT} 个）"
        out: list[str] = []
        for item in raw:
            text = str(item)
            if len(text) > MAX_ARG_LENGTH:
                return [], f"单个参数过长（上限 {MAX_ARG_LENGTH} 字符）"
            if "\x00" in text:
                return [], "参数里不能包含空字符"
            out.append(text)
        return out, None

    async def _ensure_session(self) -> Any:
        if self._session is not None:
            return self._session
        if self._session_factory is None:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                "技能脚本执行缺少沙箱会话",
                suggestion="这是平台内部错误，请反馈；临时可改用「脚本执行」模式。",
            )
        self._session_cm = self._session_factory()
        self._session = await self._session_cm.__aenter__()
        return self._session

    async def aclose(self) -> None:
        if self._session_cm is not None:
            try:
                await self._session_cm.__aexit__(None, None, None)
            finally:
                self._session_cm = None
                self._session = None
