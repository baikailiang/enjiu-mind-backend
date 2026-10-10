"""
参数提取器（Parameter Extractor）：按字段 Schema 用 LLM 从非结构化文本提取参数。

配置：
{
    "input": "{{#start_1.query#}}",
    "fields": [
        {"name": "order_id", "type": "string", "description": "订单号", "required": true},
        {"name": "amount", "type": "number", "description": "金额", "required": false}
    ],
    "provider": "...", "model": "...", "api_key": "", "api_base": ""
}

输出：每个字段平铺为输出变量（{{#node.order_id#}}）。类型强转：string/number/boolean/array。
"""
import json
import re
from typing import Any

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)
from app.core.workflow_engine.executors.llm import chat_completion, resolve_llm_config

_SYSTEM = (
    "你是一个参数提取器。从用户输入中提取指定字段，只输出一个 JSON 对象（键为字段名，值为提取结果），"
    "不要输出任何解释、markdown 代码块或其他内容。未提到的可选字段省略。"
)

_TYPES = {"string", "number", "boolean", "array"}


class ParameterExtractorExecutor(NodeExecutor):
    node_type = "parameter_extractor"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        fields = [f for f in (ctx.get("fields") or []) if isinstance(f, dict) and f.get("name")]
        if not fields:
            raise ClassifiedError(
                ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                f"参数提取节点 {ctx.node.id} 未配置提取字段",
                suggestion="至少添加一个字段（名称 + 类型），字段会平铺为该节点的输出变量。",
            )
        for f in fields:
            if str(f.get("type") or "string") not in _TYPES:
                raise ClassifiedError(
                    ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                    f"字段 {f['name']} 的类型 {f.get('type')!r} 不受支持（可选：string/number/boolean/array）",
                )
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", str(f["name"])):
                raise ClassifiedError(
                    ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                    f"字段名 {f['name']!r} 非法（需为英文标识符）",
                )

        text = str(ctx.resolve(ctx.get("input") or "")).strip()
        if not text:
            raise ClassifiedError(
                ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                f"参数提取节点 {ctx.node.id} 的输入为空",
                suggestion="检查 input 引用的上游变量是否存在。",
            )

        schema_lines = "\n".join(
            f"- {f['name']} ({f.get('type', 'string')}"
            + (f"，{f['description']}" if f.get("description") else "")
            + (f"，必填" if f.get("required") else "，可选")
            + ")"
            for f in fields
        )
        user_prompt = f"需要提取的字段：\n{schema_lines}\n\n用户输入：\n{text}\n\n只输出 JSON："

        cfg = resolve_llm_config(
            provider=str(ctx.get("provider") or "custom"),
            model=str(ctx.get("model") or ""),
            api_base=str(ctx.get("api_base") or ""),
            api_key=str(ctx.get("api_key") or ""),
            # 与 LLM 节点同一套链路：带 model_type 时优先去模型中心解析凭据，
            # 只在模型中心配了密钥的部署里提取器也能直接跑
            model_type=str(ctx.get("model_type") or ""),
            node_id=ctx.node.id,
            tenant_id=ctx.tenant_id,
        )
        raw, usage, _ = await chat_completion(
            cfg,
            [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user_prompt}],
            temperature=0.0,
            max_tokens=int(ctx.get("max_tokens") or 512),
            timeout=_clamp(ctx.get("timeout"), 60.0),
            stream=False,
        )

        parsed = _parse_json_loose(raw)
        if parsed is None or not isinstance(parsed, dict):
            raise ClassifiedError(
                ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                f"模型输出无法解析为 JSON 对象：{raw.strip()[:120]}",
                suggestion="换用结构化输出更稳定的模型，或在提示词中让上游文本更规范。",
                detail={"raw_output": raw.strip()[:500]},
            )

        params: dict[str, Any] = {}
        missing_required: list[str] = []
        for f in fields:
            name = str(f["name"])
            ftype = str(f.get("type") or "string")
            required = bool(f.get("required"))
            if name not in parsed or parsed[name] is None:
                if required:
                    missing_required.append(name)
                continue
            try:
                params[name] = _coerce(parsed[name], ftype)
            except (ValueError, TypeError):
                raise ClassifiedError(
                    ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                    f"字段 {name} 的值 {parsed[name]!r} 无法转换为 {ftype}",
                    detail={"field": name, "raw_value": parsed[name], "expected_type": ftype},
                )
        if missing_required:
            raise ClassifiedError(
                ErrorCode.REQUIRED_PARAM_MISSING,
                f"必填参数缺失：{'、'.join(missing_required)}",
                suggestion="输入文本中不包含必填信息；把字段设为可选，或在下游用条件分支处理缺失场景。",
                detail={"missing": missing_required},
            )

        ctx.emit_log("info", f"提取到 {len(params)}/{len(fields)} 个字段")
        return NodeExecutionResult(
            outputs=params,
            metadata={"inputs": {"input": text, "fields": [f["name"] for f in fields]}, "raw_output": raw.strip()[:500]},
            usage=usage,
        )


def _parse_json_loose(text: str) -> Any:
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    # 从混杂文本中截取第一个 {...}
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    return None


def _coerce(value: Any, ftype: str) -> Any:
    if ftype == "number":
        if isinstance(value, bool):
            raise ValueError(value)
        if isinstance(value, (int, float)):
            return value
        text = str(value).strip()
        return float(text) if any(c in text for c in ".eE") else int(text)
    if ftype == "boolean":
        if isinstance(value, bool):
            return value
        t = str(value).strip().lower()
        if t in ("true", "1", "yes", "是"):
            return True
        if t in ("false", "0", "no", "否"):
            return False
        raise ValueError(value)
    if ftype == "array":
        if isinstance(value, list):
            return value
        parsed = json.loads(str(value))
        if not isinstance(parsed, list):
            raise ValueError(value)
        return parsed
    return str(value)


def _clamp(raw, default: float) -> float:
    try:
        return max(1.0, min(float(raw), 600.0))
    except (TypeError, ValueError):
        return default
