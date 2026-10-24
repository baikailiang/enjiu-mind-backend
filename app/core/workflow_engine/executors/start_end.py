"""
开始 / 结束节点执行器。

- Start：校验运行输入是否符合节点声明的输入 Schema，输出即输入；
  文档 / 图片类型在这里把 `asset://id` 复核成可信描述（tenant + workflow）；
- End：把配置中声明的输出变量（引用或字面量）聚合为工作流输出。
"""
import asyncio
import re
from typing import Any

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_ASSET_TYPES = {"document": 1, "image": 4}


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
            provided = ctx.inputs.get(name)
            if isinstance(provided, str) and not provided.strip():
                provided = None
            if provided is not None:
                outputs[name] = await _coerce_input(provided, vtype, name, ctx)
            elif var.get("default") is not None:
                outputs[name] = await _coerce_input(var["default"], vtype, name, ctx)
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


async def _coerce_input(value: Any, vtype: str, name: str, ctx: NodeExecutionContext) -> Any:
    if vtype in _ASSET_TYPES:
        return await _resolve_asset_input(value, vtype, name, ctx)
    return _coerce(value, vtype, name)


async def _resolve_asset_input(
    value: Any, vtype: str, name: str, ctx: NodeExecutionContext
) -> Any:
    """把上传资产引用解析成可信描述；不存在 / 过期 / 跨工作流都在这里失败。"""
    from app.services import workflow_input_service as assets

    max_items = _ASSET_TYPES[vtype]
    try:
        items = await asyncio.to_thread(
            assets.resolve_input_assets,
            value,
            tenant_id=ctx.tenant_id,
            workflow_id=ctx.workflow_id,
            kind=vtype,
            max_items=max_items,
        )
    except assets.InputAssetError as exc:
        raise ValueError(f"输入参数 {name!r}：{exc}") from exc
    if not items:
        raise ValueError(f"输入参数 {name!r} 需要上传一个文件")
    if vtype == "document":
        return items[0]
    if isinstance(value, (list, tuple)) or len(items) > 1:
        return items
    return items[0]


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
