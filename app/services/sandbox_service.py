"""OpenSandbox 隔离执行服务。

code 节点与技能包脚本共用这里：每次执行创建一个一次性沙箱，写入文件后
用直接 argv 执行，最后销毁。沙箱默认拒绝全部出站网络，不挂载宿主目录，
也不注入后端环境变量。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, AsyncIterator, Optional

from app.core.config import settings
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.sandbox_types import SandboxInputFile

logger = logging.getLogger(__name__)

_WORKSPACE = "/workspace"
_INPUT_PATH = "/workspace/.enjiu_input"
_INPUT_DIR = "/workspace/inputs"
_INPUT_MANIFEST_PATH = "/workspace/inputs/manifest.json"
_MAX_TIMEOUT = 600.0
_MAX_SCRIPT_BYTES = 10 * 1024 * 1024

_SCRIPT_INTERPRETERS = {
    ".py": "python3",
    ".js": "node",
    ".mjs": "node",
    ".cjs": "node",
    ".sh": "bash",
    ".bash": "bash",
}


@dataclass
class SandboxRunResult:
    stdout: str
    stderr: str
    exit_code: Optional[int]
    duration_ms: int
    sandbox_id: Optional[str]
    truncated: bool = False
    error_name: Optional[str] = None
    error_message: Optional[str] = None


def is_configured() -> bool:
    return bool(
        str(settings.OPENSANDBOX_API_KEY or "").strip()
        and str(settings.OPENSANDBOX_DOMAIN or "").strip()
    )


def _require_configured() -> None:
    if is_configured():
        return
    raise ClassifiedError(
        ErrorCode.SANDBOX_UNAVAILABLE,
        "隔离执行沙箱未配置：缺少 OPENSANDBOX_API_KEY 或 OPENSANDBOX_DOMAIN",
        suggestion=(
            "在部署环境配置 OpenSandbox Server 地址与 API Key；"
            "密钥只放环境变量/密钥管理系统，不要写进代码或数据库。"
        ),
    )


def _connection_config():
    from opensandbox.config import ConnectionConfig

    return ConnectionConfig(
        domain=str(settings.OPENSANDBOX_DOMAIN).strip(),
        protocol=str(settings.OPENSANDBOX_PROTOCOL or "http").strip(),
        api_key=str(settings.OPENSANDBOX_API_KEY).strip(),
        use_server_proxy=bool(settings.OPENSANDBOX_USE_SERVER_PROXY),
        request_timeout=timedelta(seconds=60),
    )


def _clamp_timeout(raw: Any, *, default: float = 120.0) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = default
    return max(1.0, min(value, _MAX_TIMEOUT))


def _ttl_seconds(timeout: float) -> int:
    grace = max(0, int(settings.OPENSANDBOX_TTL_GRACE_SECONDS or 0))
    return int(min(3600, max(60, timeout + grace)))


def _resource_limits() -> dict[str, str]:
    return {
        "cpu": str(settings.OPENSANDBOX_CPU or "0.5"),
        "memory": str(settings.OPENSANDBOX_MEMORY or "384Mi"),
    }


def _safe_relative_path(raw: str) -> str:
    path = str(raw or "").replace("\\", "/").strip()
    if not path or path.startswith("/"):
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            f"沙箱文件路径非法：{raw!r}",
            suggestion="只允许技能包内的相对路径。",
        )
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            f"沙箱文件路径非法：{raw!r}",
            suggestion="只允许技能包内的相对路径，不能包含 .. 或空目录。",
        )
    return path


def _safe_input_name(raw: str) -> str:
    """上传文件在 `/workspace/inputs/` 下的文件名（最后一道路径校验）。

    物化器已经做过净化与去重；这里仍然拒绝绝对路径、`..` 与控制字符，
    防止未来别的调用方绕过物化器直接传名字。
    """
    name = str(raw or "").replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", "..") or "\x00" in name or any(ord(ch) < 0x20 for ch in name):
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            f"沙箱输入文件名非法：{raw!r}",
            suggestion="文件名不能为空、不能包含路径分隔符或控制字符。",
        )
    return name[:160]


def script_interpreter(script_path: str) -> str:
    from pathlib import PurePosixPath

    suffix = PurePosixPath(str(script_path or "")).suffix.lower()
    interpreter = _SCRIPT_INTERPRETERS.get(suffix)
    if not interpreter:
        raise ClassifiedError(
            ErrorCode.SKILL_SCRIPT_NOT_FOUND,
            f"暂不支持执行该类型的脚本：{script_path}",
            suggestion="当前隔离运行时支持 Python、JavaScript、Shell 脚本。",
            detail={"script": script_path, "supported": sorted(_SCRIPT_INTERPRETERS)},
        )
    return interpreter


def validate_script_files(
    files: dict[str, bytes], script_path: str
) -> tuple[str, str]:
    """校验脚本存在于包里，返回 (规范化路径, 解释器)。"""
    normalized = _safe_relative_path(script_path)
    if normalized not in files:
        raise ClassifiedError(
            ErrorCode.SKILL_SCRIPT_NOT_FOUND,
            f"技能包中找不到脚本：{script_path}",
            suggestion="在节点中重新选择技能包内的脚本文件。",
            detail={"script": script_path},
        )
    return normalized, script_interpreter(normalized)


def _write_entries(
    files: dict[str, bytes],
    *,
    input_text: Optional[str] = None,
    input_files: Optional[list[SandboxInputFile]] = None,
    input_manifest: Optional[dict[str, Any]] = None,
):
    from opensandbox.models.filesystem import WriteEntry

    total = 0
    entries = []
    for raw_path, raw_data in files.items():
        path = _safe_relative_path(raw_path)
        data = raw_data if isinstance(raw_data, bytes) else str(raw_data).encode("utf-8")
        if len(data) > _MAX_SCRIPT_BYTES:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"技能包文件过大：{path}（{len(data)} 字节）",
                suggestion="技能包单文件上限为 10MB；请精简脚本/附件后重试。",
                detail={"path": path, "bytes": len(data)},
            )
        total += len(data)
        if total > int(settings.OPENSANDBOX_MAX_UPLOAD_BYTES):
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                "技能包总大小超过沙箱上传上限",
                suggestion="请精简技能包内容，或调大 OPENSANDBOX_MAX_UPLOAD_BYTES。",
                detail={"bytes": total},
            )
        mode = 755 if path.startswith("scripts/") or path.startswith("_selftest/") else 644
        entries.append(WriteEntry(path=f"{_WORKSPACE}/{path}", data=data, mode=mode))
    if input_text is not None:
        entries.append(
            WriteEntry(
                path=_INPUT_PATH,
                data=str(input_text).encode("utf-8"),
                mode=644,
            )
        )

    inputs = list(input_files or [])
    max_files = int(getattr(settings, "WORKFLOW_INPUT_SANDBOX_MAX_FILES", 10) or 0)
    if max_files > 0 and len(inputs) > max_files:
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            f"一次最多复制 {max_files} 个文件到沙箱，当前 {len(inputs)} 个",
            suggestion="减少节点引用的文件数量，或调大 WORKFLOW_INPUT_SANDBOX_MAX_FILES。",
            detail={"files": len(inputs), "limit": max_files},
        )
    max_bytes = int(getattr(settings, "WORKFLOW_INPUT_SANDBOX_MAX_BYTES", 20 * 1024 * 1024) or 0)
    per_file_limit = int(getattr(settings, "WORKFLOW_INPUT_MAX_BYTES", 20 * 1024 * 1024) or 0)
    input_total = 0
    used_names: set[str] = set()
    for item in inputs:
        name = _safe_input_name(item.name)
        key = name.casefold()
        if key in used_names:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"沙箱输入文件名重复：{name}",
                suggestion="同名文件会在写入前自动改名；请重新运行以重新物化资产。",
            )
        if input_manifest is not None and key == "manifest.json":
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                "输入文件名 manifest.json 与清单文件冲突",
                suggestion="给上传文件改名后重新上传。",
            )
        used_names.add(key)
        data = item.data if isinstance(item.data, bytes) else bytes(item.data)
        if per_file_limit > 0 and len(data) > per_file_limit:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"沙箱输入文件过大：{name}（{len(data)} 字节）",
                suggestion="重新上传更小的文件。",
                detail={"name": name, "bytes": len(data)},
            )
        input_total += len(data)
        if max_bytes > 0 and input_total > max_bytes:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"沙箱输入文件总量超过 {max_bytes // 1024 // 1024}MB",
                suggestion="减少文件数量或压缩文件，或调大 WORKFLOW_INPUT_SANDBOX_MAX_BYTES。",
                detail={"bytes": input_total, "limit": max_bytes},
            )
        entries.append(
            WriteEntry(path=f"{_INPUT_DIR}/{name}", data=data, mode=644)
        )
    if input_manifest is not None:
        manifest_data = json.dumps(input_manifest, ensure_ascii=False, indent=2).encode("utf-8")
        if max_bytes > 0 and input_total + len(manifest_data) > max_bytes:
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                "沙箱输入文件与清单总量超过上限",
                suggestion="减少文件数量或压缩文件后重试。",
            )
        entries.append(
            WriteEntry(path=_INPUT_MANIFEST_PATH, data=manifest_data, mode=644)
        )
    return entries


def _cap_output(text: str) -> tuple[str, bool]:
    limit = max(1024, int(settings.OPENSANDBOX_MAX_OUTPUT_BYTES or 1024 * 1024))
    raw = str(text or "").encode("utf-8")
    if len(raw) <= limit:
        return str(text or ""), False
    return raw[:limit].decode("utf-8", errors="replace") + "\n...[输出已截断]", True


async def _destroy_quietly(sandbox: Any) -> None:
    try:
        await asyncio.wait_for(sandbox.destroy(), timeout=15)
    except Exception as exc:  # noqa: BLE001
        # TTL 是最后一道兜底；这里不能让清理异常覆盖业务错误。
        logger.warning("OpenSandbox 销毁失败（将由 TTL 兜底）：%s", exc)


async def _create_sandbox(timeout: float, kind: str, metadata: Optional[dict[str, str]] = None):
    from opensandbox import Sandbox
    from opensandbox.models.sandboxes import NetworkPolicy

    safe_metadata = {"app": "enjiu-mind", "kind": kind}
    for key, value in (metadata or {}).items():
        if value is not None:
            # OpenSandbox metadata 是 Kubernetes label 语义：只允许字母数字/._-
            # 且 ≤63 字符。脚本路径里的 / 不能直接透传。
            text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("._-")
            safe_metadata[str(key)] = (text or "na")[:63]
    try:
        return await Sandbox.create(
            str(settings.OPENSANDBOX_IMAGE or "enjiu-sandbox-runtime:1"),
            connection_config=_connection_config(),
            timeout=timedelta(seconds=_ttl_seconds(timeout)),
            ready_timeout=timedelta(
                seconds=max(10, int(settings.OPENSANDBOX_READY_TIMEOUT_SECONDS or 60))
            ),
            resource=_resource_limits(),
            network_policy=NetworkPolicy(default_action="deny"),
            metadata=safe_metadata,
        )
    except asyncio.TimeoutError as exc:
        raise ClassifiedError(
            ErrorCode.SANDBOX_TIMEOUT,
            "创建隔离沙箱超时",
            suggestion="检查 OpenSandbox Server 和 Docker 运行时是否健康、镜像是否已拉取。",
            detail={"kind": kind, "timeout": timeout},
        ) from exc
    except Exception as exc:  # noqa: BLE001 - SDK/网络异常统一转成可读错误
        from opensandbox.exceptions import SandboxException

        timeout_exc = isinstance(exc, SandboxException) and any(
            word in str(exc).lower()
            for word in ("timeout", "timed out", "deadline")
        )
        raise ClassifiedError(
            ErrorCode.SANDBOX_TIMEOUT if timeout_exc else ErrorCode.SANDBOX_UNAVAILABLE,
            f"无法创建隔离沙箱：{exc}",
            suggestion=(
                "检查 OpenSandbox Server 地址/API Key、Docker 守护进程和镜像是否可用；"
                "若沙箱在远端，确认 OPENSANDBOX_USE_SERVER_PROXY=true。"
            ),
            detail={"kind": kind, "image": str(settings.OPENSANDBOX_IMAGE or "")},
        ) from exc


async def run_files(
    files: dict[str, bytes],
    command: list[str],
    *,
    timeout: float,
    kind: str,
    input_text: Optional[str] = None,
    input_files: Optional[list[SandboxInputFile]] = None,
    input_manifest: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, str]] = None,
) -> SandboxRunResult:
    """把文件写进一次性沙箱，按直接 argv 执行命令，返回 stdout/stderr。

    `input_files` 是节点引用的用户上传资产：写到 `/workspace/inputs/`，
    同时把变量值替换后的元数据（含沙箱内 path）作为 `input_manifest` 写入；
    **文件字节不进入命令参数、环境变量或节点 metadata**。
    """
    _require_configured()
    if not command or not all(isinstance(part, str) for part in command):
        raise ClassifiedError(
            ErrorCode.SANDBOX_CONFIG_ERROR,
            "隔离执行命令为空或格式非法",
            suggestion="脚本执行命令必须是解释器 + 脚本路径的 argv 列表。",
        )
    timeout = _clamp_timeout(timeout)
    entries = _write_entries(
        files,
        input_text=input_text,
        input_files=input_files,
        input_manifest=input_manifest,
    )
    sandbox = await _create_sandbox(timeout, kind, metadata)

    sandbox_id = getattr(sandbox, "id", None) or getattr(sandbox, "sandbox_id", None)
    started = time.monotonic()
    cleanup_task: Optional[asyncio.Task] = None
    try:
        from opensandbox.models.execd import RunCommandOpts

        await sandbox.files.write_files(entries)
        execution = await sandbox.commands.run(
            command,
            opts=RunCommandOpts(
                working_directory=_WORKSPACE,
                timeout=timedelta(seconds=timeout),
                envs={
                    "PYTHONIOENCODING": "utf-8",
                    "PYTHONUNBUFFERED": "1",
                },
            ),
        )

        stdout = "".join(
            getattr(item, "text", "") or "" for item in (execution.logs.stdout or [])
        )
        stderr = "".join(
            getattr(item, "text", "") or "" for item in (execution.logs.stderr or [])
        )
        error = execution.error
        error_name = getattr(error, "name", None) if error else None
        error_message = getattr(error, "value", None) if error else None
        if error_message and not stderr:
            # 只有在采集不到 stderr 时才用沙箱错误对象兜底。它通常只是
            # 「CommandExecError: <退出码>」，若无条件覆盖，Python 自己写出的
            # traceback 就没了 —— 用户改不了脚本（缺陷 Q2）。
            stderr = (
                f"{error_name}: {error_message}" if error_name else str(error_message)
            )

        stdout, truncated_out = _cap_output(stdout)
        stderr, truncated_err = _cap_output(stderr)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if execution.complete and getattr(execution.complete, "execution_time_in_millis", None):
            elapsed_ms = int(execution.complete.execution_time_in_millis)
        # OpenSandbox 在命令超时/被沙箱终止时返回 CommandExecError(-1)，
        # 而不是抛 asyncio.TimeoutError；这里按耗时把它归到沙箱超时，
        # 避免用户看到“退出码 -1”却不知道是超时还是脚本逻辑错误。
        if (
            str(error_name or "") == "CommandExecError"
            and execution.exit_code in (-1, None)
            and elapsed_ms >= int(timeout * 1000 * 0.8)
        ):
            raise ClassifiedError(
                ErrorCode.SANDBOX_TIMEOUT,
                f"隔离沙箱执行超时或在超时后被终止（{timeout:g}s）",
                suggestion="增大节点超时；检查脚本是否无限循环、阻塞等待网络或资源耗尽。",
                detail={
                    "kind": kind,
                    "sandbox_id": str(sandbox_id) if sandbox_id else None,
                    "exit_code": execution.exit_code,
                },
            )
        return SandboxRunResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=execution.exit_code,
            duration_ms=elapsed_ms,
            sandbox_id=str(sandbox_id) if sandbox_id else None,
            truncated=truncated_out or truncated_err,
            error_name=str(error_name) if error_name else None,
            error_message=str(error_message) if error_message else None,
        )
    except asyncio.TimeoutError as exc:
        raise ClassifiedError(
            ErrorCode.SANDBOX_TIMEOUT,
            f"隔离沙箱执行超时（{timeout:g}s）",
            suggestion="增大节点超时；脚本应避免无限循环或长时间阻塞。",
            detail={"kind": kind, "sandbox_id": str(sandbox_id) if sandbox_id else None},
        ) from exc
    except ClassifiedError:
        raise
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        timed_out = any(
            word in message.lower() for word in ("timeout", "timed out", "deadline")
        )
        raise ClassifiedError(
            ErrorCode.SANDBOX_TIMEOUT if timed_out else ErrorCode.SANDBOX_UNAVAILABLE,
            f"隔离沙箱执行失败：{message[:500]}",
            suggestion=(
                "检查 OpenSandbox Server、沙箱镜像与网络连通性；"
                "如果脚本本身报错，请查看 stderr/运行日志。"
            ),
            detail={"kind": kind, "sandbox_id": str(sandbox_id) if sandbox_id else None},
        ) from exc
    finally:
        if sandbox is not None:
            cleanup_task = asyncio.create_task(_destroy_quietly(sandbox))
            try:
                # shield: 节点被上层取消时，销毁任务仍会继续跑，TTL 再兜底一次。
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                logger.info("沙箱执行被取消，销毁任务转入后台：%s", sandbox_id)
                raise


# ── 会话化沙箱（技能包 Agent 模式）──────────────────────────────────────────


def _parse_execution(
    execution: Any,
    *,
    started: float,
    timeout: float,
    kind: str,
    sandbox_id: Optional[str],
) -> SandboxRunResult:
    """把 OpenSandbox 的一次命令结果翻成 `SandboxRunResult`。

    与 `run_files` 里的解析逻辑同口径（stdout/stderr 合并、输出截断、超时归因）。
    单独抽出来给会话化沙箱用；`run_files` 保持原样不动 —— 那条链路已经在真机
    验证过，本轮不给它换实现。
    """
    stdout = "".join(
        getattr(item, "text", "") or "" for item in (execution.logs.stdout or [])
    )
    stderr = "".join(
        getattr(item, "text", "") or "" for item in (execution.logs.stderr or [])
    )
    error = execution.error
    error_name = getattr(error, "name", None) if error else None
    error_message = getattr(error, "value", None) if error else None
    if error_message and not stderr:
        stderr = str(error_message)
    if error and error_message and error_name and error_name not in stderr:
        stderr = f"{error_name}: {error_message}"

    stdout, truncated_out = _cap_output(stdout)
    stderr, truncated_err = _cap_output(stderr)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if execution.complete and getattr(execution.complete, "execution_time_in_millis", None):
        elapsed_ms = int(execution.complete.execution_time_in_millis)
    # 与 run_files 一致：CommandExecError + 退出码 -1 且耗时接近超时 = 沙箱把它杀了，
    # 不能当成脚本自己的逻辑错误报给用户。
    if (
        str(error_name or "") == "CommandExecError"
        and execution.exit_code in (-1, None)
        and elapsed_ms >= int(timeout * 1000 * 0.8)
    ):
        raise ClassifiedError(
            ErrorCode.SANDBOX_TIMEOUT,
            f"隔离沙箱执行超时或在超时后被终止（{timeout:g}s）",
            suggestion="增大节点超时；检查脚本是否无限循环、阻塞等待网络或资源耗尽。",
            detail={
                "kind": kind,
                "sandbox_id": sandbox_id,
                "exit_code": execution.exit_code,
            },
        )
    return SandboxRunResult(
        stdout=stdout,
        stderr=stderr,
        exit_code=execution.exit_code,
        duration_ms=elapsed_ms,
        sandbox_id=sandbox_id,
        truncated=truncated_out or truncated_err,
        error_name=str(error_name) if error_name else None,
        error_message=str(error_message) if error_message else None,
    )


class SandboxSession:
    """一个节点内可复用的沙箱：建一次、跑多次、最后销毁。

    为什么需要它：`run_files` 是「一次调用一个沙箱」，而技能包的 Agent 模式要在
    同一个工作区里连着跑多轮脚本（前一步的产物往往就是下一步的输入）。用
    `run_files` 跑 N 轮就要重建 N 次沙箱、重传整包，既慢又会让中间产物丢失。

    与 `run_files` 同一条安全边界：一次性沙箱、默认拒绝出站网络、不挂载宿主目录。
    """

    def __init__(self, sandbox: Any, sandbox_id: Optional[str], kind: str) -> None:
        self._sandbox = sandbox
        self.sandbox_id = sandbox_id
        self.kind = kind

    async def write_input(self, text: str) -> None:
        """把本轮 stdin 写到约定的输入文件（脚本以 `< /workspace/.enjiu_input` 读）。"""
        from opensandbox.models.filesystem import WriteEntry

        await self._sandbox.files.write_files(
            [WriteEntry(path=_INPUT_PATH, data=str(text).encode("utf-8"), mode=644)]
        )

    async def run(
        self,
        command: list[str],
        *,
        timeout: float,
        stdin: Optional[str] = None,
    ) -> SandboxRunResult:
        """在同一个沙箱里执行一条命令（argv 直传，不做 shell 字符串插值）。"""
        if not command or not all(isinstance(part, str) for part in command):
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                "隔离执行命令为空或格式非法",
                suggestion="脚本执行命令必须是解释器 + 脚本路径的 argv 列表。",
            )
        timeout = _clamp_timeout(timeout)
        if stdin is not None:
            await self.write_input(stdin)
        started = time.monotonic()
        try:
            from opensandbox.models.execd import RunCommandOpts

            execution = await self._sandbox.commands.run(
                command,
                opts=RunCommandOpts(
                    working_directory=_WORKSPACE,
                    timeout=timedelta(seconds=timeout),
                    envs={
                        "PYTHONIOENCODING": "utf-8",
                        "PYTHONUNBUFFERED": "1",
                    },
                ),
            )
            return _parse_execution(
                execution,
                started=started,
                timeout=timeout,
                kind=self.kind,
                sandbox_id=self.sandbox_id,
            )
        except asyncio.TimeoutError as exc:
            raise ClassifiedError(
                ErrorCode.SANDBOX_TIMEOUT,
                f"隔离沙箱执行超时（{timeout:g}s）",
                suggestion="增大节点超时；脚本应避免无限循环或长时间阻塞。",
                detail={"kind": self.kind, "sandbox_id": self.sandbox_id},
            ) from exc
        except ClassifiedError:
            raise
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            timed_out = any(
                word in message.lower() for word in ("timeout", "timed out", "deadline")
            )
            raise ClassifiedError(
                ErrorCode.SANDBOX_TIMEOUT if timed_out else ErrorCode.SANDBOX_UNAVAILABLE,
                f"隔离沙箱执行失败：{message[:500]}",
                suggestion=(
                    "检查 OpenSandbox Server、沙箱镜像与网络连通性；"
                    "如果脚本本身报错，请查看 stderr/运行日志。"
                ),
                detail={"kind": self.kind, "sandbox_id": self.sandbox_id},
            ) from exc

    async def close(self) -> None:
        await _destroy_quietly(self._sandbox)


@asynccontextmanager
async def open_session(
    files: dict[str, bytes],
    *,
    timeout: float,
    kind: str = "skill-agent",
    input_files: Optional[list[SandboxInputFile]] = None,
    input_manifest: Optional[dict[str, Any]] = None,
    metadata: Optional[dict[str, str]] = None,
) -> AsyncIterator[SandboxSession]:
    """开一个会话化沙箱，把技能包整包写进工作区，退出 with 时销毁。

    `input_files` / `input_manifest` 是本次节点引用的上传资产：与一次性
    `run_files` 同一套落盘规则（`/workspace/inputs/` + manifest），供 Agent
    随后执行的脚本读取。仅文本/图片直读时不会创建沙箱，由工具内存完成。

    `timeout` 同时用于 TTL 与默认命令超时；调用方按剩余预算自己钳制每次 `run`。
    """
    _require_configured()
    timeout = _clamp_timeout(timeout)
    sandbox = await _create_sandbox(timeout, kind, metadata)
    sandbox_id = getattr(sandbox, "id", None) or getattr(sandbox, "sandbox_id", None)
    try:
        try:
            await sandbox.files.write_files(
                _write_entries(
                    files,
                    input_files=input_files,
                    input_manifest=input_manifest,
                )
            )
        except ClassifiedError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ClassifiedError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                f"技能包文件写入隔离沙箱失败：{str(exc)[:500]}",
                suggestion="检查 OpenSandbox Server 与技能包完整性后重试。",
                detail={"kind": kind, "files": len(files)},
            ) from exc
        yield SandboxSession(sandbox, str(sandbox_id) if sandbox_id else None, kind)
    finally:
        cleanup_task = asyncio.create_task(_destroy_quietly(sandbox))
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            logger.info("沙箱会话被取消，销毁任务转入后台：%s", sandbox_id)
            raise

