"""
列表操作节点（List Operator）：无代码完成过滤/排序/切片/字段提取。

配置：
{
    "input": "{{#iter_1.results#}}",
    "filter": {"field": "score", "operator": "gte", "value": 0.5},   // 可选
    "sort":   {"field": "score", "order": "desc"},                    // 可选
    "limit": 10, "offset": 0,                                         // 可选
    "map_field": "text"                                               // 可选：提取字段成新列表
}
输出：{items, count}
"""
from typing import Any

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)
from app.core.workflow_engine.executors.if_else import _OPS, _as_number


class ListOperatorExecutor(NodeExecutor):
    node_type = "list_operator"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        items = ctx.resolve(ctx.get("input"))
        if not isinstance(items, list):
            raise ClassifiedError(
                ErrorCode.LIST_OPERATOR_INPUT_NOT_LIST,
                f"列表操作的输入必须是数组，实际为 {type(items).__name__}",
                suggestion="检查 input 引用的上游变量是否为数组（迭代 results、代码返回的列表等）。",
                detail={"actual_type": type(items).__name__},
            )

        result = list(items)
        steps: list[str] = []

        flt = ctx.get("filter")
        if isinstance(flt, dict) and flt.get("operator"):
            op_name = str(flt["operator"])
            fn = _OPS.get(op_name)
            if fn is None:
                raise ClassifiedError(
                    ErrorCode.LIST_OPERATOR_UNSUPPORTED_OPERATOR,
                    f"过滤运算符 {op_name!r} 不受支持",
                    suggestion="可复用条件分支节点的全部运算符（eq/gt/contains/...）。",
                )
            field = str(flt.get("field") or "")
            raw_value = ctx.resolve(flt.get("value"))

            def _keep(item: Any) -> bool:
                left = _dig(item, field) if field else item
                return bool(fn(left, raw_value))

            before = len(result)
            result = [x for x in result if _keep(x)]
            steps.append(f"filter[{op_name}]{before}→{len(result)}")

        sort_cfg = ctx.get("sort")
        if isinstance(sort_cfg, dict) and sort_cfg.get("field"):
            field = str(sort_cfg["field"])
            reverse = str(sort_cfg.get("order") or "asc").lower() == "desc"

            def _key(item: Any):
                v = _dig(item, field)
                n = _as_number(v)
                return (0, n) if n is not None else (1, str(v if v is not None else ""))

            try:
                result.sort(key=_key, reverse=reverse)
                steps.append(f"sort[{field}{' desc' if reverse else ''}]")
            except TypeError as exc:
                raise ClassifiedError(
                    ErrorCode.LIST_OPERATOR_SORT_TYPE_ERROR,
                    f"排序失败：字段 {field} 的值类型不可比较（{exc}）",
                ) from exc

        offset = _to_int(ctx.get("offset"), 0)
        limit = _to_int(ctx.get("limit"), None)
        if offset > 0 or limit is not None:
            result = result[offset:] if limit is None else result[offset: offset + limit]
            steps.append(f"slice[{offset}:{(offset + limit) if limit is not None else ''}]")

        map_field = str(ctx.get("map_field") or "").strip()
        if map_field:
            result = [_dig(x, map_field) for x in result]
            steps.append(f"map[{map_field}]")

        return NodeExecutionResult(
            outputs={"items": result, "count": len(result)},
            metadata={"inputs": {"input_count": len(items)}, "steps": steps},
        )


def _dig(item: Any, path: str) -> Any:
    cur = item
    for part in [p for p in path.split(".") if p]:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def _to_int(raw: Any, default) -> Any:
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default
