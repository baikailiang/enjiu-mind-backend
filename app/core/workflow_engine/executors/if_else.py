"""
条件分支（If-Else）节点执行器。

配置结构：
{
  "cases": [
    {"id": "c1", "title": "包含关键词",
     "logical": "and",
     "conditions": [{"left": "{{#start_1.query#}}", "operator": "contains", "right": "退款"}]}
  ]
}
分支 sourceHandle 约定：case-<case_id> / else。按顺序求值，命中即停。
"""
import json
import operator as pyop
from typing import Any

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_OPS = {
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    # 数值等于/不等于：两侧都必须能转成数字，非数值或缺失值不命中。
    # eq/ne 保持严格相等语义不变（10 与 "10" 不相等）。
    "num_eq": lambda a, b: _num_eq(a, b),
    "num_ne": lambda a, b: _num_ne(a, b),
    "gt": lambda a, b: _cmp(a, b) > 0,
    "gte": lambda a, b: _cmp(a, b) >= 0,
    "lt": lambda a, b: _cmp(a, b) < 0,
    "lte": lambda a, b: _cmp(a, b) <= 0,
    "contains": lambda a, b: str(b) in str(a if a is not None else ""),
    "not_contains": lambda a, b: str(b) not in str(a if a is not None else ""),
    "startswith": lambda a, b: str(a if a is not None else "").startswith(str(b)),
    "endswith": lambda a, b: str(a if a is not None else "").endswith(str(b)),
    "empty": lambda a, _b: _is_empty(a),
    "not_empty": lambda a, _b: not _is_empty(a),
    "null": lambda a, _b: a is None,
    "not_null": lambda a, _b: a is not None,
    "true": lambda a, _b: a is True,
    "false": lambda a, _b: a is False,
    "in": lambda a, b: a in _as_list(b),
    "not_in": lambda a, b: a not in _as_list(b),
}


class IfElseExecutor(NodeExecutor):
    node_type = "if_else"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        cases = ctx.get("cases") or []
        evaluated: list[dict[str, Any]] = []
        branch = "else"

        for case in cases:
            if not isinstance(case, dict) or not case.get("id"):
                continue
            case_id = str(case["id"])
            logical = str(case.get("logical") or "and").lower()
            results: list[bool] = []
            detail: list[dict[str, Any]] = []
            for cond in case.get("conditions") or []:
                if not isinstance(cond, dict):
                    continue
                ok = self._eval_condition(ctx, cond)
                results.append(ok)
                detail.append(
                    {
                        "left": _display(ctx.pool.resolve_config(cond.get("left"))),
                        "operator": cond.get("operator"),
                        "right": _display(ctx.pool.resolve_config(cond.get("right"))),
                        "passed": ok,
                    }
                )
            passed = all(results) if logical == "and" else any(results)
            evaluated.append({"case_id": case_id, "title": case.get("title", case_id), "passed": passed, "conditions": detail})
            if passed:
                branch = f"case-{case_id}"
                break

        return NodeExecutionResult(
            outputs={},
            metadata={"branch": branch, "evaluated": evaluated, "inputs": {"cases": len(cases)}},
        )

    def branch_taken(self, node, result: NodeExecutionResult) -> str | None:
        return result.metadata.get("branch")

    def _eval_condition(self, ctx: NodeExecutionContext, cond: dict[str, Any]) -> bool:
        op_name = str(cond.get("operator") or "eq")
        fn = _OPS.get(op_name)
        if fn is None:
            raise ValueError(f"不支持的条件运算符：{op_name!r}（节点 {ctx.node.id}）")
        left = ctx.resolve(cond.get("left"))
        right = ctx.resolve(cond.get("right"))
        return bool(fn(left, right))


def _cmp(a: Any, b: Any) -> int:
    """数值优先比较；两侧均可转数字按数字，否则按字符串。"""
    na, nb = _as_number(a), _as_number(b)
    if na is not None and nb is not None:
        return (na > nb) - (na < nb)
    sa, sb = str(a if a is not None else ""), str(b if b is not None else "")
    return (sa > sb) - (sa < sb)


def _as_number(v: Any) -> float | None:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        t = v.strip()
        try:
            return float(t)
        except ValueError:
            return None
    return None


def _num_pair(a: Any, b: Any) -> tuple[float, float] | None:
    na, nb = _as_number(a), _as_number(b)
    if na is None or nb is None:
        return None
    return na, nb


def _num_eq(a: Any, b: Any) -> bool:
    pair = _num_pair(a, b)
    return pair is not None and pair[0] == pair[1]


def _num_ne(a: Any, b: Any) -> bool:
    pair = _num_pair(a, b)
    return pair is not None and pair[0] != pair[1]


def _is_empty(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip() == ""
    if isinstance(v, (list, tuple, dict)):
        return len(v) == 0
    return False


def _as_list(v: Any) -> list[Any]:
    if isinstance(v, (list, tuple)):
        return list(v)
    if isinstance(v, str):
        t = v.strip()
        if t.startswith("["):
            try:
                parsed = json.loads(t)
                if isinstance(parsed, list):
                    return parsed
            except json.JSONDecodeError:
                pass
        return [p.strip() for p in t.split(",") if p.strip()]
    return [v]


def _display(v: Any) -> Any:
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return v
