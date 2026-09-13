"""
变量赋值器（Variable Assigner）：对工作流全局变量执行赋值。

全局变量在图 DSL 的 features.global_variables 中声明：
{"name": "counter", "type": "number", "value": 0}

节点配置：
{
    "target": "counter",
    "action": "overwrite | append | clear",
    "value": "{{#...#}} 或字面量"     // overwrite/append 使用
}

语义：
- overwrite：覆盖为新值（类型按声明宽松转换）；
- append：字符串拼接 / 数字相加 / 列表追加（按当前值类型）；
- clear：置为 null。
输出：{value: 赋值后的最新值}
"""
from typing import Any

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

# 全局变量的保留命名空间（VariablePool 中的虚拟节点 ID）
GLOBAL_NS = "_global"


class VariableAssignerExecutor(NodeExecutor):
    node_type = "variable_assigner"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        target = str(ctx.get("target") or "").strip()
        action = str(ctx.get("action") or "overwrite")
        if not target:
            raise ClassifiedError(
                ErrorCode.VARIABLE_ASSIGN_TARGET_NOT_DECLARED,
                f"赋值节点 {ctx.node.id} 未指定目标全局变量",
                suggestion="在节点配置中选择目标变量（需先在画布的全局变量中声明）。",
            )
        declared = _declared_global_vars(ctx.graph)
        if target not in declared:
            raise ClassifiedError(
                ErrorCode.VARIABLE_ASSIGN_TARGET_NOT_DECLARED,
                f"全局变量 {target!r} 未在图的全局变量中声明",
                suggestion="在工作流设置（features.global_variables）中先声明该变量，再使用赋值节点。",
                detail={"declared": list(declared.keys())},
            )
        vtype = str(declared[target].get("type") or "string")

        found, current = ctx.pool.get_ref(f"{GLOBAL_NS}.{target}")
        if not found:
            current = declared[target].get("value")

        new_value: Any = None
        if action == "clear":
            new_value = None
        elif action == "append":
            incoming = ctx.resolve(ctx.get("value"))
            new_value = _append(current, incoming, target)
        elif action == "overwrite":
            incoming = ctx.resolve(ctx.get("value"))
            new_value = _coerce_by_declared(incoming, vtype, target)
        else:
            raise ClassifiedError(
                ErrorCode.VARIABLE_ASSIGN_TARGET_NOT_DECLARED,
                f"不支持的赋值动作：{action!r}（可选 overwrite/append/clear）",
            )

        # 写回全局命名空间
        globals_map = dict(ctx.pool.get_node_outputs(GLOBAL_NS))
        globals_map[target] = new_value
        ctx.pool.set_node_outputs(GLOBAL_NS, globals_map)

        ctx.emit_log("info", f"全局变量 {target} {action} → {new_value!r}")
        return NodeExecutionResult(
            outputs={"value": new_value},
            metadata={"inputs": {"target": target, "action": action}, "variable_type": vtype},
        )


def _declared_global_vars(graph) -> dict[str, dict]:
    declared = (graph.features or {}).get("global_variables")
    if not isinstance(declared, list):
        return {}
    return {str(v.get("name")): v for v in declared if isinstance(v, dict) and v.get("name")}


def _append(current: Any, incoming: Any, name: str) -> Any:
    if current is None:
        return incoming
    if isinstance(current, list):
        return [*current, incoming] if not isinstance(incoming, list) else [*current, *incoming]
    if isinstance(current, (int, float)) and not isinstance(current, bool):
        n = _as_number(incoming)
        if n is None:
            raise ClassifiedError(
                ErrorCode.VARIABLE_TYPE_MISMATCH,
                f"全局变量 {name} 是数字，追加值 {incoming!r} 不是数字",
                suggestion="数字变量的 append 语义为相加；如需拼接请改用 overwrite 并先转字符串。",
            )
        return current + n
    return str(current) + str(incoming if incoming is not None else "")


def _coerce_by_declared(value: Any, vtype: str, name: str) -> Any:
    try:
        if vtype == "number":
            if isinstance(value, bool):
                raise ValueError(value)
            if isinstance(value, (int, float)):
                return value
            text = str(value).strip()
            return float(text) if any(c in text for c in ".eE") else int(text)
        if vtype == "boolean":
            if isinstance(value, bool):
                return value
            t = str(value).strip().lower()
            if t in ("true", "1", "yes", "是"):
                return True
            if t in ("false", "0", "no", "否"):
                return False
            raise ValueError(value)
        if isinstance(value, (dict, list)):
            return value
        return str(value)
    except ValueError as exc:
        raise ClassifiedError(
            ErrorCode.VARIABLE_TYPE_MISMATCH,
            f"全局变量 {name} 声明为 {vtype}，值 {value!r} 无法转换",
            detail={"declared_type": vtype, "value": value},
        ) from exc


def _as_number(v: Any) -> float | None:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None
