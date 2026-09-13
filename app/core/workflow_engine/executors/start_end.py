"""
开始 / 结束节点执行器。

- Start：校验运行输入是否符合节点声明的输入 Schema，输出即输入；
- End：把配置中声明的输出变量（引用或字面量）聚合为工作流输出。
"""
import re
from typing import Any

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


class StartExecutor(NodeExecutor):
    node_type = "start"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        declared = ctx.get("variables") or []
        outputs: dict[str, Any] = {}
        missing: list[str] = []
        for var in declared:
            if not isinstance(var, dict) or not var.get("name"):
                continue
            name = str(var["name"])
            vtype = var.get("type", "string")
            required = bool(var.get("required", False))
            if name in ctx.inputs and ctx.inputs[name] is not None:
                outputs[name] = _coerce(ctx.inputs[name], vtype, name)
            elif var.get("default") is not None:
                outputs[name] = _coerce(var["default"], vtype, name)
            elif required:
                missing.append(name)

        if missing:
            raise ValueError("缺少必填输入参数：" + "、".join(missing))

        return NodeExecutionResult(
            outputs=outputs,
            metadata={"inputs": outputs, "declared": len(declared)},
        )


class EndExecutor(NodeExecutor):
    node_type = "end"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        declared = ctx.get("outputs") or []
        outputs: dict[str, Any] = {}
        inputs_snapshot: dict[str, Any] = {}
        for item in declared:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            name = str(item["name"])
            value = ctx.resolve(item.get("value"))
            outputs[name] = value
            inputs_snapshot[name] = value

        return NodeExecutionResult(
            outputs=outputs,
            metadata={"inputs": inputs_snapshot, "output_names": list(outputs.keys())},
        )


def _coerce(value: Any, vtype: str, name: str) -> Any:
    """按声明类型做宽松转换，失败给出可读错误。"""
    try:
        if vtype == "number":
            if isinstance(value, bool):
                return int(value)
            if isinstance(value, (int, float)):
                return value
            text = str(value).strip()
            return float(text) if any(c in text for c in ".eE") else int(text)
        if vtype == "object":
            if isinstance(value, (dict, list)):
                return value
            parsed = _parse_json_like(str(value))
            return parsed if parsed is not None else value
        # string：容器转 JSON 文本
        if vtype == "string" and isinstance(value, (dict, list)):
            import json

            return json.dumps(value, ensure_ascii=False)
        return value
    except (ValueError, TypeError):
        raise ValueError(f"输入参数 {name!r} 无法转换为 {vtype} 类型")


def _parse_json_like(text: str) -> Any:
    import json

    t = text.strip()
    if t and (t[0] in "{["):
        try:
            return json.loads(t)
        except json.JSONDecodeError:
            return None
    return None
