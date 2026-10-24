"""
代码执行节点（OS 子进程沙箱）。

设计：
- 用户代码在独立子进程中运行（Python 用当前解释器 -I 隔离模式；JS 用 node），
  通过 stdin 传入 JSON 载荷，stdout 末行回传 JSON 结果，`__WF_RESULT__` 为分隔标记；
- 超时由父进程 asyncio.wait_for 强制 kill，用户 print 输出被收集为 logs；
- 约定：代码必须定义 main(variables) 函数并返回 dict（非 dict 会被包装为 {"output": ...}）；
- 沙箱边界 = OS 进程隔离 + 超时杀进程 + **最小环境变量** + **POSIX 资源上限**。

⚠️ **这不是完整沙箱**，要堵死必须上容器。当前能挡住的与挡不住的：

挡得住：
- 读 `os.environ` 拿密钥 —— 子进程**不继承**父进程环境（只透传 PATH/TEMP 等
  与安全无关的几个键）。安全审计 F-002 曾复现「代码节点直接读出 .env 里的
  MYSQL_PASSWORD 所在行」，靠的就是环境继承与工作目录在项目根；
- 相对路径读项目文件 —— 工作目录改成一次性临时目录；
- 粗暴的资源耗尽 —— POSIX 上设 RLIMIT_AS/CPU/NPROC/FSIZE。

挡不住（需要容器才能解决，文档必须提示用户不要在代码节点放敏感凭据）：
- 读**绝对路径**的任意文件、发起任意网络连接、探测内网。
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from typing import Any

from app.core.config import settings
from app.core.workflow_engine import asset_materializer
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.sandbox_types import SandboxInputFile
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)
from app.services import sandbox_service

_RESULT_MARK = "__WF_RESULT__"
_DEFAULT_TIMEOUT = 60.0
_MAX_TIMEOUT = 300.0

#: 子进程内存上限（RLIMIT_AS）。512MB 够跑常规数据处理，又不至于把机器吃干
_MAX_MEMORY_BYTES = 512 * 1024 * 1024
#: 子进程可创建的最大进程数（挡 fork bomb）
_MAX_PROCS = 64
#: 子进程可写的单文件上限
_MAX_FILE_BYTES = 64 * 1024 * 1024

#: 允许透传给子进程的环境变量。**白名单**而不是黑名单：
#: 黑名单永远会漏掉下一个新增的密钥变量（.env 里目前就有 MYSQL_PASSWORD、
#: MILVUS_TOKEN 等），白名单只需要在「确实需要」时才加。
_SAFE_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR",
    "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "PYTHONIOENCODING",
})


def _sandbox_env(workdir: str) -> dict[str, str]:
    """构造子进程的最小环境。不透传 os.environ，避免密钥随环境泄漏。"""
    env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    # HOME/TMPDIR 指向一次性临时目录，别让用户代码往真实家目录写东西
    env["HOME"] = workdir
    env["TMPDIR"] = workdir
    return env


def _limit_resources() -> None:
    """POSIX 子进程资源上限。Windows 没有 resource 模块，直接跳过。

    在 preexec_fn 里执行，只影响即将 exec 的子进程。
    每一项都单独 try —— 不同内核/容器对某些 rlimit 可能不支持，
    一项失败不应该让整个代码节点挂掉。
    """
    try:
        import resource
    except ImportError:
        return
    limits = (
        ("RLIMIT_AS", _MAX_MEMORY_BYTES),
        ("RLIMIT_CPU", int(_MAX_TIMEOUT) + 5),
        ("RLIMIT_NPROC", _MAX_PROCS),
        ("RLIMIT_FSIZE", _MAX_FILE_BYTES),
    )
    for name, soft in limits:
        res = getattr(resource, name, None)
        if res is None:
            continue
        try:
            _cur_soft, hard = resource.getrlimit(res)
            hard = soft if hard == resource.RLIM_INFINITY else max(soft, hard)
            resource.setrlimit(res, (soft, hard))
        except (ValueError, OSError):
            continue


def _preexec() -> None:
    """preexec_fn 入口。"""
    _limit_resources()


_PY_RUNNER = r'''
import sys, json

# Windows 下 stdin/stdout 默认跟随本地编码（GBK），强制 UTF-8 保证中文不乱码
try:
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

MARK = "__WF_RESULT__"

def _emit(obj):
    sys.stdout.write("\n" + MARK + "\n")
    sys.stdout.write(json.dumps(obj, ensure_ascii=False))

def _main():
    payload = json.loads(sys.stdin.read() or "{}")
    code = payload.get("code") or ""
    variables = payload.get("variables") or {}
    namespace = {"__name__": "__wf_code__"}
    exec(compile(code, "<workflow_code>", "exec"), namespace)
    fn = namespace.get("main")
    if not callable(fn):
        _emit({"ok": False, "error": "代码必须定义 main(variables) 函数"})
        return
    result = fn(variables)
    _emit({"ok": True, "result": result})

try:
    _main()
except SystemExit:
    raise
except BaseException as e:
    try:
        _emit({"ok": False, "error": type(e).__name__ + ": " + str(e)})
    except BaseException:
        sys.exit(1)
    sys.exit(1)
'''

_JS_RUNNER = """
let raw = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', (c) => { raw += c; });
process.stdin.on('end', () => {
  const emit = (obj) => {
    process.stdout.write('\\n__WF_RESULT__\\n');
    process.stdout.write(JSON.stringify(obj));
  };
  try {
    const payload = JSON.parse(raw || '{}');
    const factory = new Function('variables', '"use strict";\\n' + payload.code +
      '\\n;if (typeof main !== "function") { throw new Error("代码必须定义 main(variables) 函数"); }' +
      '\\nreturn main(variables);');
    const result = factory(payload.variables || {});
    emit({ ok: true, result: result === undefined ? null : result });
  } catch (e) {
    emit({ ok: false, error: String((e && e.message) || e) });
  }
});
""".replace("__WF_RESULT__", _RESULT_MARK)


class CodeExecutor(NodeExecutor):
    node_type = "code"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        # 总开关：代码节点无法在应用层做成真沙箱（读绝对路径 / 联网挡不住），
        # 对安全要求高的部署可以直接停用它。放在最前面，连语言都不解析
        if not settings.WORKFLOW_CODE_NODE_ENABLED:
            raise ClassifiedError(
                ErrorCode.NODE_DISABLED,
                "代码节点已被管理员停用",
                suggestion="请联系管理员；需要执行自定义逻辑时改用 HTTP 请求或模板节点。",
            )

        language = ctx.get("language", "python3")
        code = str(ctx.get("code") or "")
        variables = ctx.resolve_config(ctx.get("variables") or [])
        timeout = _clamp_timeout(ctx.get("timeout"))

        # variables 配置是 [{name, value}] 列表，解析后转 dict
        if isinstance(variables, list):
            kv: dict[str, Any] = {}
            for item in variables:
                if isinstance(item, dict) and item.get("name"):
                    kv[str(item["name"])] = item.get("value")
            variables = kv
        if not isinstance(variables, dict):
            variables = {"variables": variables}

        use_sandbox = self._use_sandbox()
        input_files: list[SandboxInputFile] = []
        if asset_materializer.has_asset_refs(variables):
            if not use_sandbox:
                raise ClassifiedError(
                    ErrorCode.SANDBOX_CONFIG_ERROR,
                    "代码节点引用了上传文件，但当前是本地执行后端",
                    suggestion=(
                        "文件变量只支持 OpenSandbox 隔离执行："
                        "把 CODE_EXECUTION_BACKEND 设为 opensandbox 并配置沙箱服务后重试。"
                    ),
                )
            materialized = await asyncio.to_thread(
                asset_materializer.materialize_code_variables,
                variables,
                tenant_id=ctx.tenant_id,
                workflow_id=ctx.workflow_id,
            )
            variables = materialized.value
            input_files = materialized.files
            if input_files:
                ctx.emit_log(
                    "info",
                    f"已复制 {len(input_files)} 个文件到沙箱 {asset_materializer.INPUT_DIR}"
                    f"（合计 {materialized.total_bytes // 1024}KB）",
                )

        payload = json.dumps({"code": code, "variables": variables}, ensure_ascii=False)

        if use_sandbox:
            return await self._execute_in_sandbox(ctx, language, payload, timeout, input_files)

        if language == "python3":
            command = [sys.executable, "-I", "-c", _PY_RUNNER]
        else:
            node_bin = shutil.which("node")
            if not node_bin:
                raise ClassifiedError(
                    ErrorCode.CODE_RUNTIME_ERROR,
                    "未找到 Node.js 运行时，无法执行 JavaScript 代码",
                    suggestion="请在运行后端的机器上安装 Node.js，并确认 node 命令已加入 PATH 环境变量。",
                    detail={"phase": "check_runtime", "language": language},
                )
            command = [node_bin, "-e", _JS_RUNNER]

        # 一次性工作目录：用户代码里的相对路径落在这里，而不是项目根目录。
        #
        # `ignore_cleanup_errors=True` 是必需的，不是保险起见：Windows 上进程被
        # kill 之后，系统仍会短暂占着它当初的 cwd，`TemporaryDirectory` 退出时的
        # rmtree 会抛 `PermissionError: [WinError 32]` —— 那会把真正的超时/业务错误
        # 盖掉，用户看到的是「另一个程序正在使用此文件」这种莫名其妙的报错。
        # 清理失败最多留个临时目录，不该影响节点结果。
        with tempfile.TemporaryDirectory(
            prefix="wf-code-", ignore_cleanup_errors=True
        ) as workdir:
            spawn_kwargs: dict[str, Any] = {
                "stdin": asyncio.subprocess.PIPE,
                "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.PIPE,
                # 最小环境：不透传 os.environ，密钥不随环境泄漏
                "env": _sandbox_env(workdir),
                "cwd": workdir,
            }
            # Windows 不支持 preexec_fn，传了会直接抛 ValueError
            if sys.platform != "win32":
                spawn_kwargs["preexec_fn"] = _preexec

            try:
                proc = await asyncio.create_subprocess_exec(*command, **spawn_kwargs)
            except NotImplementedError as exc:
                # uvicorn --reload 在 Windows 下使用 SelectorEventLoop，不支持异步子进程。
                # 该异常没有消息，必须转成用户能看懂、能行动的原因。
                raise ClassifiedError(
                    ErrorCode.CODE_RUNTIME_ERROR,
                    "代码还没有开始运行：后端当前以热重载模式（--reload）启动，Windows 下无法执行代码节点",
                    suggestion="这是运行环境的配置限制，与代码逻辑无关：请去掉 --reload 重启后端服务，再重新试运行。",
                    detail={"phase": "spawn_subprocess", "language": language},
                ) from exc
            except OSError as exc:
                raise ClassifiedError(
                    ErrorCode.CODE_RUNTIME_ERROR,
                    f"无法启动代码运行进程：{exc}",
                    suggestion="检查运行后端的机器上 Python / Node.js 环境是否可用，以及磁盘、内存是否充足。",
                    detail={"phase": "spawn_subprocess", "language": language},
                ) from exc

            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    proc.communicate(payload.encode("utf-8")), timeout=timeout
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                # 图运行时引擎级超时会先触发（消息权威）；此分支兜底独立调用场景
                raise TimeoutError(f"代码执行超时（{timeout:g} 秒），进程已被终止")

        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        logs = [line for line in stdout.splitlines() if line and not line.startswith(_RESULT_MARK)]
        parsed = _parse_result(stdout)
        if parsed is None:
            detail = stderr.strip()[:500] or "无输出"
            raise RuntimeError(f"代码运行进程异常退出（退出码 {proc.returncode}）：{detail}")

        ok, result, error = parsed
        if not ok:
            # 子进程上报的语法错误转成真正的 SyntaxError，供错误分类为 PYTHON_SYNTAX_ERROR
            if error and error.startswith("SyntaxError"):
                raise SyntaxError(error)
            raise RuntimeError(error or "代码执行失败")

        outputs = _ensure_serializable(result)
        # 按节点声明的 outputs 裁剪 + 类型强转（审计 A2）：多余输出不泄漏进变量池，
        # 声明类型与实际不符时给出明确的 CODE_OUTPUT_ERROR，而不是让下游拿到错误类型
        outputs = _apply_output_contract(outputs, ctx.get("outputs"), ctx.node.id)
        return NodeExecutionResult(
            outputs=outputs,
            metadata={"language": language, "logs": logs[-50:], "timeout": timeout},
        )

    @staticmethod
    def _use_sandbox() -> bool:
        backend = str(
            getattr(settings, "CODE_EXECUTION_BACKEND", "auto") or "auto"
        ).strip().lower()
        if backend == "local":
            return False
        if backend == "opensandbox":
            return True
        if backend != "auto":
            raise ClassifiedError(
                ErrorCode.SANDBOX_CONFIG_ERROR,
                f"CODE_EXECUTION_BACKEND 配置非法：{backend!r}",
                suggestion="只支持 auto / opensandbox / local。",
            )
        # auto：配置了 OpenSandbox 就优先隔离执行；未配置时保留原来的本地路径。
        return sandbox_service.is_configured()

    async def _execute_in_sandbox(
        self,
        ctx: NodeExecutionContext,
        language: str,
        payload: str,
        timeout: float,
        input_files: list[SandboxInputFile],
    ) -> NodeExecutionResult:
        runner_name = "runner.py" if language == "python3" else "runner.js"
        runner = _PY_RUNNER if language == "python3" else _JS_RUNNER
        if language == "python3":
            command = [
                "sh", "-c", 'exec "$0" -I "$1" < "$2"',
                "python3", f"/workspace/{runner_name}", "/workspace/payload.json",
            ]
        else:
            command = [
                "sh", "-c", 'exec "$0" "$1" < "$2"',
                "node", f"/workspace/{runner_name}", "/workspace/payload.json",
            ]
        result = await sandbox_service.run_files(
            {runner_name: runner.encode("utf-8"), "payload.json": payload.encode("utf-8")},
            command,
            timeout=timeout,
            kind="code",
            input_files=input_files,
            metadata={"node_id": ctx.node.id, "language": language},
        )
        parsed = _parse_result(result.stdout)
        if parsed is None:
            detail = (result.stderr or result.error_message or "").strip()[:800] or "无输出"
            raise ClassifiedError(
                ErrorCode.CODE_RUNTIME_ERROR,
                f"代码在隔离沙箱中异常退出（退出码 {result.exit_code}）：{detail}",
                suggestion=(
                    "查看运行详情中的 stderr；确认沙箱镜像包含所需解释器和依赖，"
                    "并检查脚本是否主动退出或输出超限。"
                ),
                detail={
                    "sandbox_id": result.sandbox_id,
                    "exit_code": result.exit_code,
                    "truncated": result.truncated,
                },
            )
        ok, result_value, error = parsed
        if not ok:
            if error and error.startswith("SyntaxError"):
                raise SyntaxError(error)
            raise ClassifiedError(
                ErrorCode.CODE_RUNTIME_ERROR,
                error or "代码执行失败",
                suggestion="查看代码与变量后重试；沙箱内的 stderr 只在运行详情中保留。",
                detail={
                    "sandbox_id": result.sandbox_id,
                    "exit_code": result.exit_code,
                },
            )

        outputs = _apply_output_contract(
            _ensure_serializable(result_value), ctx.get("outputs"), ctx.node.id
        )
        logs = [
            line for line in result.stdout.splitlines()
            if line and not line.startswith(_RESULT_MARK)
        ]
        return NodeExecutionResult(
            outputs=outputs,
            metadata={
                "language": language,
                "logs": logs[-50:],
                "timeout": timeout,
                "execution_backend": "opensandbox",
                "sandbox_id": result.sandbox_id,
                "duration_ms": result.duration_ms,
                "output_truncated": result.truncated,
                "input_file_count": len(input_files),
                "input_file_bytes": sum(len(item.data) for item in input_files),
            },
        )


def _clamp_timeout(raw: Any) -> float:
    try:
        t = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    return max(1.0, min(t, _MAX_TIMEOUT))


def _parse_result(stdout: str) -> tuple[bool, Any, str] | None:
    """从 stdout 中提取分隔标记后的 JSON。"""
    idx = stdout.rfind(_RESULT_MARK)
    if idx < 0:
        return None
    tail = stdout[idx + len(_RESULT_MARK):].strip()
    try:
        data = json.loads(tail)
    except json.JSONDecodeError:
        return None
    return bool(data.get("ok")), data.get("result"), str(data.get("error") or "")


def _ensure_serializable(result: Any) -> dict[str, Any]:
    if result is None:
        return {}
    if not isinstance(result, dict):
        result = {"output": result}
    try:
        return json.loads(json.dumps(result, ensure_ascii=False, default=str))
    except (TypeError, ValueError) as exc:
        raise ClassifiedError(
            ErrorCode.CODE_OUTPUT_ERROR,
            f"代码返回值无法转换为 JSON：{exc}",
            suggestion="main(variables) 的返回值只能包含 JSON 支持的基础类型（字典/列表/数字/字符串/布尔/空值）；如有其他对象，请先转成基础类型。",
        ) from exc


def _apply_output_contract(
    outputs: dict[str, Any], declared: Any, node_id: str
) -> dict[str, Any]:
    """按 code 节点声明的 outputs 裁剪 + 类型强转。

    审计 A2：声明是契约——多余输出要裁掉（不污染变量池、不带出敏感中间值），
    声明类型要做强转（下游按声明取到的就是声明类型）。未声明（空/非列表）时
    原样返回，兼容没有声明契约的老工作流。
    """
    if not isinstance(declared, list) or not declared:
        return outputs
    spec: dict[str, str] = {}
    for item in declared:
        if isinstance(item, dict) and item.get("name"):
            spec[str(item["name"])] = str(item.get("type") or "string")
    if not spec:
        return outputs

    cleaned: dict[str, Any] = {}
    for name, value in outputs.items():
        if name not in spec:
            continue  # 声明外的键直接裁剪
        cleaned[name] = _coerce_output(value, spec[name], node_id, name)
    return cleaned


def _coerce_output(value: Any, type_name: str, node_id: str, name: str) -> Any:
    """把单个输出强转为声明类型；转不了抛 CODE_OUTPUT_ERROR（激活这个曾经死掉的码）。"""
    try:
        if type_name == "string":
            return "" if value is None else str(value)
        if type_name == "number":
            if isinstance(value, bool):
                raise ValueError("布尔值不能作为数字")
            n = float(value)
            return int(n) if n.is_integer() else n
        if type_name == "boolean":
            if isinstance(value, bool):
                return value
            if value in (0, 1):
                return bool(value)
            if isinstance(value, str) and value.strip().lower() in ("true", "false"):
                return value.strip().lower() == "true"
            raise ValueError(f"无法转为布尔：{value!r}")
        if type_name == "object":
            if not isinstance(value, dict):
                raise ValueError("不是对象")
            return value
        if type_name == "array":
            if not isinstance(value, list):
                raise ValueError("不是数组")
            return value
    except (TypeError, ValueError) as exc:
        raise ClassifiedError(
            ErrorCode.CODE_OUTPUT_ERROR,
            f"代码节点 {node_id} 输出 {name} 与声明类型 {type_name} 不符：{exc}",
            suggestion="检查 main(variables) 的返回值与节点「输出」声明的类型是否一致。",
        ) from exc
    return value  # 未识别类型：原样返回
