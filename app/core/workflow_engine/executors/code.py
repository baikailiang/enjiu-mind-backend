"""
代码执行节点（OS 子进程沙箱）。

设计：
- 用户代码在独立子进程中运行（Python 用当前解释器 -I 隔离模式；JS 用 node），
  通过 stdin 传入 JSON 载荷，stdout 末行回传 JSON 结果，`__WF_RESULT__` 为分隔标记；
- 超时由父进程 asyncio.wait_for 强制 kill，用户 print 输出被收集为 logs；
- 约定：代码必须定义 main(variables) 函数并返回 dict（非 dict 会被包装为 {"output": ...}）；
- 沙箱边界 = OS 进程隔离 + 超时杀进程。代码可访问网络与临时目录，但无法访问
  引擎进程内存与数据库连接。文档需明确提示不要在代码节点中放置敏感凭据。
"""
import asyncio
import json
import shutil
import sys
from typing import Any

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_RESULT_MARK = "__WF_RESULT__"
_DEFAULT_TIMEOUT = 60.0
_MAX_TIMEOUT = 300.0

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

        payload = json.dumps({"code": code, "variables": variables}, ensure_ascii=False)

        if language == "python3":
            command = [sys.executable, "-I", "-c", _PY_RUNNER]
        else:
            node_bin = shutil.which("node")
            if not node_bin:
                raise RuntimeError("未找到 node 运行时，无法执行 JavaScript 代码节点")
            command = [node_bin, "-e", _JS_RUNNER]

        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise RuntimeError(f"代码沙箱进程启动失败：{exc}") from exc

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
            raise RuntimeError(f"代码沙箱异常退出（exit={proc.returncode}）：{detail}")

        ok, result, error = parsed
        if not ok:
            # 子进程上报的语法错误转成真正的 SyntaxError，供错误分类为 PYTHON_SYNTAX_ERROR
            if error and error.startswith("SyntaxError"):
                raise SyntaxError(error)
            raise RuntimeError(error or "代码执行失败")

        outputs = _ensure_serializable(result)
        return NodeExecutionResult(
            outputs=outputs,
            metadata={"language": language, "logs": logs[-50:], "timeout": timeout},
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
        raise RuntimeError(f"代码返回值无法序列化为 JSON：{exc}") from exc
