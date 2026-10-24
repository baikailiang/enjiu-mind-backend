"""
列表操作节点（List Operator）：无代码完成过滤/排序/切片/字段提取。

配置：
{
    "input": "{{#iter_1.results#}}",                                  // 数组或 JSON 数组字符串
    "filter": {"field": "score", "operator": "gte", "value": 0.5},   // 可选
    "sort":   {"field": "score", "order": "desc"},                   // 可选
    "limit": 10, "offset": 0,                                         // 可选；limit 留空=不限，0=0 条
    "map_field": "text",                                              // 可选：提取字段成新列表
    "map_missing": "keep"                                             // keep(默认)/skip/error
}
排序规则：可转数字的值先按方向排序，非数字/缺失值整体排在最后（内部也按方向排序）。
输出：{items, count}
"""
import json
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
        coerced_from_json = False
        if isinstance(items, str) and items.strip().startswith("["):
            try:
                parsed = json.loads(items)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                items = parsed
                coerced_from_json = True
        if not isinstance(items, list):
            raise ClassifiedError(
                ErrorCode.LIST_OPERATOR_INPUT_NOT_LIST,
                f"列表操作的输入必须是数组，实际为 {type(items).__name__}",
                suggestion=(
                    "检查 input 引用的上游变量是否为数组（迭代 results、代码返回的列表等）；"
                    "JSON 数组字符串（如 \"[...]\"）会自动解析，但格式必须合法。"
                ),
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
            numeric: list[tuple[float, Any]] = []
            non_numeric: list[tuple[str, Any]] = []
            for item in result:
                value = _dig(item, field)
                number = _as_number(value)
                if number is not None:
                    numeric.append((number, item))
                else:
                    non_numeric.append((str(value if value is not None else ""), item))
            numeric.sort(key=lambda pair: pair[0], reverse=reverse)
            non_numeric.sort(key=lambda pair: pair[0], reverse=reverse)
            result = [item for _, item in numeric] + [item for _, item in non_numeric]
            steps.append(f"sort[{field}{' desc' if reverse else ''}]")

        offset = _to_int(ctx.get("offset"), 0)
        limit = _to_int(ctx.get("limit"), None)
        if offset > 0 or limit is not None:
            result = result[offset:] if limit is None else result[offset: offset + limit]
            steps.append(f"slice[{offset}:{(offset + limit) if limit is not None else ''}]")

        map_field = str(ctx.get("map_field") or "").strip()
        if map_field:
            map_missing = str(ctx.get("map_missing") or "keep").lower()
            if map_missing not in {"keep", "skip", "error"}:
                map_missing = "keep"
            mapped: list[Any] = []
            for index, item in enumerate(result):
                value = _dig(item, map_field)
                if value is None:
                    if map_missing == "skip":
                        continue
                    if map_missing == "error":
                        raise ClassifiedError(
                            ErrorCode.LIST_OPERATOR_MAP_MISSING,
                            f"字段提取失败：结果第 {index + 1} 条缺少字段 {map_field!r}",
                            suggestion=(
                                "确认上游列表元素都包含该字段；"
                                "或将「缺失处理」改为保留空值/跳过缺失项。"
                            ),
                            detail={"field": map_field, "index": index},
                        )
                mapped.append(value)
            result = mapped
            steps.append(f"map[{map_field}{'' if map_missing == 'keep' else f' {map_missing}'}]")

        return NodeExecutionResult(
            outputs={"items": result, "count": len(result)},
            metadata={
                "inputs": {"input_count": len(items)},
                "steps": steps,
                "coerced_from_json_string": coerced_from_json,
            },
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
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError, OverflowError):
        return default
