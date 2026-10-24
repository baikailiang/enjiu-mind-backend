"""
参数提取器（Parameter Extractor）：按字段 Schema 用 LLM 从非结构化文本提取参数。

配置：
{
    "input": "{{#start_1.query#}}",
    "fields": [
        {"name": "order_id", "type": "string", "description": "订单号", "required": true},
        {"name": "amount", "type": "number", "description": "金额", "required": false},
        {"name": "tags", "type": "array", "item_type": "string", "description": "标签"}
    ],
    "provider": "...", "model": "...", "api_key": "", "api_base": "",
    "timeout": 300, "max_tokens": 2048
}

输出：每个字段平铺为输出变量（{{#node.order_id#}}）。类型强转：string/number/boolean/array。

必填语义（与旧版的关键差异）：
    必填字段「没提取到」不再等价于「提取到一个空值」。模型返回 null、空字符串、
    空数组、空对象，或自报 `_missing` 里包含该字段，都算缺失 → REQUIRED_PARAM_MISSING。
    布尔字段按三态处理：true / false / null（未提及），避免「客户没提发票」被
    静默当成「客户明确说不需要发票」。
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
from app.core.workflow_engine.extractor_schema import (
    ExtractorConfigError,
    validate_extractor_config,
)

#: 单次提取的默认超时。旧版这里写死 60s，用户界面上没有任何入口能改，
#: 而要求「完整复述原文」这类长值字段时 6 个字段就必然撞墙（缺陷 D2）。
#: 真机实测同一份配置两次跑分别耗时 133s / >179s，所以默认取 300s；
#: engine 侧对 parameter_extractor 也有同值的节点超时默认
#: （NODE_TYPE_DEFAULT_TIMEOUT），两层不会互相打架。
_DEFAULT_TIMEOUT = 300.0
#: 留给引擎外层 wait_for 的余量：两层用同一个 timeout 配置时，让 LLM 层先超时，
#: 这样才能给出「模型 xxx 在 Ns 内没返回」这种带模型名的可执行提示（缺陷 D3）
_TIMEOUT_HEADROOM = 1.0
#: 默认输出上限。512 对多字段/长值场景偏小，容易被静默截断（缺陷 D2）
_DEFAULT_MAX_TOKENS = 2048
_MAX_TOKENS_MIN = 16
_MAX_TOKENS_MAX = 8192
#: 默认思考档位。off 更快（简单抽取 2s），但「完整复述原文」这类字段在关掉思考后
#: 会被模型判成「原文里没有」；normal/deep 的思考预算 16k/65k，长值场景实测 130～300s。
#: fast（4096）是实测下来的平衡点：复述 4 段 ≈18s，简单抽取 ≈4s，结果都正确。
_DEFAULT_THINKING = "fast"

_SYSTEM = (
    "你是一个参数提取器。根据「需要提取的字段」从「用户输入」中抽取信息，"
    "只输出一个 JSON 对象，不要输出任何解释、markdown 代码块或其他内容。\n"
    "输出规则：\n"
    "1. 键为字段名，值为提取结果，不要输出未被要求的键（\"_missing\" 除外）。\n"
    "2. 用户输入中完全没有提到的可选字段：直接省略该键。\n"
    "3. 用户输入中完全没有提到的必填字段：值必须是 null，"
    "不要用空字符串、空数组、空对象或 false 代替。\n"
    "4. 布尔字段：只有用户明确肯定或明确否定时才输出 true/false；"
    "语气不确定（如「可能吧」）或未提及一律输出 null。\n"
    "5. 额外输出一个 \"_missing\" 数组，列出用户输入中完全没有提到的必填字段名"
    "（没有则输出空数组）。\n"
    "6. 数组字段按声明的元素类型输出；不要为了凑数编造原文里没有的内容。"
)


class ParameterExtractorExecutor(NodeExecutor):
    node_type = "parameter_extractor"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        # 1. Schema 校验：与发布阶段共用 extractor_schema 里的同一份规则（缺陷 D4）
        try:
            fields = validate_extractor_config(ctx.node.data)
        except ExtractorConfigError as exc:
            raise ClassifiedError(
                ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                f"参数提取节点 {ctx.node.id}：{exc}",
                suggestion=(
                    "双击节点打开配置面板修正字段：名称只能用英文标识符且不能重名，"
                    "类型从 string/number/boolean/array 中选。"
                ),
                detail={"reason": str(exc)},
            ) from exc

        text = str(ctx.resolve(ctx.get("input") or "")).strip()
        if not text:
            raise ClassifiedError(
                ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                f"参数提取节点 {ctx.node.id} 的输入为空",
                suggestion="检查 input 引用的上游变量是否存在。",
            )

        schema_lines = "\n".join(_schema_line(f) for f in fields)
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
        node_timeout = _clamp(ctx.get("timeout"), _DEFAULT_TIMEOUT)
        max_tokens = _clamp_int(
            ctx.get("max_tokens"), _DEFAULT_MAX_TOKENS, _MAX_TOKENS_MIN, _MAX_TOKENS_MAX
        )
        # 思考档位：多数推理型模型默认开着**不设上限**的思考（qwen3.8-max 的
        # reasoning_effort 默认 xhigh），真机实测同一份「复述原文 ×6」配置会烧掉
        # 6000～12000 个思考 token、耗时 130～300s —— 这就是「长值提取必然超时」
        # 的元凶。默认取 fast（思考预算 4096）：既保住复述类字段的质量，又不会
        # 让一次简单提取跑上几分钟。面板可切 off / fast / normal / deep。
        extra_body = _thinking_body(
            str(ctx.get("thinking") or _DEFAULT_THINKING), cfg.provider, cfg.model
        )
        try:
            raw, usage, finish_reason = await chat_completion(
                cfg,
                [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user_prompt}],
                temperature=0.0,
                max_tokens=max_tokens,
                timeout=max(1.0, node_timeout - _TIMEOUT_HEADROOM),
                stream=False,
                extra_body=extra_body or None,
            )
        except ClassifiedError as exc:
            # 少数模型/网关不接受思考开关（直接 400）。拿不到「关思考」不是致命问题，
            # 摘掉参数按厂商默认再试一次，至少能出结果。
            if not extra_body or exc.code != ErrorCode.LLM_API_ERROR or "400" not in exc.message:
                raise
            ctx.emit_log("warn", f"模型不接受思考档位参数（{exc.message[:80]}），已按厂商默认重试")
            raw, usage, finish_reason = await chat_completion(
                cfg,
                [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user_prompt}],
                temperature=0.0,
                max_tokens=max_tokens,
                timeout=max(1.0, node_timeout - _TIMEOUT_HEADROOM),
                stream=False,
            )

        def _fail(code: str, message: str, suggestion: str = "", detail: dict | None = None) -> ClassifiedError:
            """构造失败异常，并把本次调用的 usage 带出去。

            旧实现失败路径完全不回传 usage，导致「调用过模型但 token 记为 0」，
            按 token 计费/限额的统计被系统性低估（缺陷 D5）。引擎与单节点试跑
            都会读 `ClassifiedError.usage`。
            """
            exc = ClassifiedError(code, message, suggestion=suggestion, detail=detail, usage=usage)
            return exc

        if finish_reason == "length":
            # 截断是静默的：模型只输出半截 JSON，_parse_json_loose 也救不回来，
            # 用户看到的是「输出无法解析为 JSON」。这里先留一条明确的日志。
            ctx.emit_log(
                "warn",
                f"模型输出达到 max_tokens 上限（{max_tokens}），字段值可能被截断；"
                "请调大「最大输出 token」或减少字段 / 精简字段描述",
            )

        parsed = _parse_json_loose(raw)
        if parsed is None or not isinstance(parsed, dict):
            raise _fail(
                ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                f"模型输出无法解析为 JSON 对象：{raw.strip()[:120]}",
                suggestion=(
                    "换用结构化输出更稳定的模型；字段较多时调大「最大输出 token」"
                    "（输出被截断也会解析失败）。"
                ),
                detail={"raw_output": raw.strip()[:500], "finish_reason": finish_reason},
            )

        # 模型自报「原文里没提到」的字段（用于识别布尔 false 这种无法从值本身
        # 区分「没有」与「否」的情形，见缺陷 D9）
        self_reported_missing = _string_set(parsed.get("_missing"))

        params: dict[str, Any] = {}
        missing_required: list[str] = []
        for f in fields:
            name = f["name"]
            ftype = f["type"]
            item_type = f.get("item_type") or ""
            required = bool(f.get("required"))

            if name not in parsed:
                if required:
                    missing_required.append(name)
                continue
            value = parsed[name]
            # 缺失判定（按可靠性从高到低）：
            # 1) 键存在但值是 null —— 提示词约定「未提到的必填字段输出 null」
            # 2) 必填且值是空容器/空白串 —— 只有能从值本身看出来的类型才算
            # 3) 必填布尔且值为 false，同时模型在 _missing 里自报「原文没提到」
            #    —— 只有布尔需要这一步：false 本身无法区分「没有」与「否」
            # 注意 _missing 只用在布尔上：模型有时会过度自报缺失（把确实存在的
            # 长文本也列进去），拿它判字符串字段会误杀正常提取。
            if value is None or (required and _is_blank(value, ftype)) or (
                required
                and ftype == "boolean"
                and value is False
                and name in self_reported_missing
            ):
                if required:
                    missing_required.append(name)
                continue
            try:
                params[name] = _coerce(value, ftype, item_type)
            except (ValueError, TypeError) as exc:
                expected = f"{ftype}<{item_type}>" if item_type and item_type != "any" else ftype
                # 元素级失败（「第 N 个元素…」）要带出来，否则用户只看到
                # 「整个数组转不了」，不知道该改哪一项
                reason = str(exc).strip()
                hint = f"（{reason}）" if reason.startswith("第 ") else ""
                raise _fail(
                    ErrorCode.EXTRACTION_SCHEMA_MISMATCH,
                    f"字段 {name} 的值 {_preview(value)} 无法转换为 {expected}{hint}",
                    suggestion=(
                        "给字段补一句明确的描述（如「金额，只要数字」「是否开票，只要 true/false」），"
                        "或把类型改成 string，在下游节点里再做转换。"
                    ),
                    detail={
                        "field": name,
                        "raw_value": value if _json_safe(value) else str(value),
                        "expected_type": expected,
                        "reason": str(exc),
                    },
                ) from exc

        if missing_required:
            raise _fail(
                ErrorCode.REQUIRED_PARAM_MISSING,
                f"必填参数缺失：{'、'.join(missing_required)}",
                suggestion=(
                    "输入文本中不包含这些必填信息；把字段设为可选，或在上游加条件分支处理缺失场景"
                    "（必填字段不会被默认值/空值顶替）。"
                ),
                detail={
                    "missing": missing_required,
                    "self_reported": sorted(self_reported_missing),
                    # 带上模型原始输出：模型偶尔会把确实存在的字段判成「没提到」，
                    # 没有原文的话用户/维护者无法判断是自己配错了还是模型抽风
                    "raw_output": raw.strip()[:500],
                },
            )

        ctx.emit_log("info", f"提取到 {len(params)}/{len(fields)} 个字段")
        return NodeExecutionResult(
            outputs=params,
            metadata={
                "inputs": {"input": text, "fields": [f["name"] for f in fields]},
                "raw_output": raw.strip()[:500],
                "model": cfg.model,
                "finish_reason": finish_reason or "",
                "max_tokens": max_tokens,
                "truncated": finish_reason == "length",
            },
            usage=usage,
        )


def _schema_line(field: dict[str, Any]) -> str:
    """字段的提示词描述：名称（类型[<元素类型>]，描述，必填/可选）。"""
    ftype = field["type"]
    item_type = field.get("item_type") or ""
    type_text = f"{ftype}<{item_type}>" if ftype == "array" and item_type and item_type != "any" else ftype
    return (
        f"- {field['name']} ({type_text}"
        + (f"，{field['description']}" if field.get("description") else "")
        + ("，必填" if field.get("required") else "，可选")
        + ")"
    )


def _is_blank(value: Any, ftype: str) -> bool:
    """必填字段的「空值」判定。

    只对**能从值本身判断**的类型生效：string 空白、array/object 空容器。
    number 的 0 与 boolean 的 false 都是合法值，不能当缺失（布尔「未提及」
    由提示词要求的 null + 模型自报的 `_missing` 识别）。
    """
    if value is None:
        return True
    if ftype == "string":
        return not str(value).strip()
    if ftype == "array":
        return isinstance(value, (list, dict, tuple, set)) and len(value) == 0
    return False


def _thinking_body(level: str, vendor: str, model: str) -> dict[str, Any]:
    """把思考档位（off/fast/normal/deep）翻译成厂商自己的生成参数。

    复用 `app.services.thinking_params`（数据在 model_catalog.THINKING_PROFILES）：
    各家的参数形态差别很大（阿里 enable_thinking、智谱 thinking.type、
    火山只有开关…），这张表已经逐家核过，不要在这里再写一份。
    不支持调档的厂商返回空字典 = 沿用厂商默认，不会因此报错。
    """
    try:
        from app.services import thinking_params
    except Exception:  # noqa: BLE001 - 依赖缺失时退回「不传参」
        return {}
    try:
        return thinking_params.thinking_body(level, vendor=vendor, model=model)
    except Exception:  # noqa: BLE001
        return {}


def _string_set(value: Any) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {str(v) for v in value if isinstance(v, (str, int))}


def _preview(value: Any) -> str:
    """错误消息里的值预览：截断长值，避免把整段文本写进错误提示。"""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return repr(text[:80])


def _json_safe(value: Any) -> bool:
    try:
        json.dumps(value, ensure_ascii=False)
        return True
    except (TypeError, ValueError):
        return False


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


def _coerce(value: Any, ftype: str, item_type: str = "") -> Any:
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
            items = value
        else:
            parsed = json.loads(str(value))
            if not isinstance(parsed, list):
                raise ValueError(value)
            items = parsed
        if not item_type or item_type == "any":
            return items
        # 声明了元素类型就逐元素强转：把「对象数组冒充字符串数组」这种
        # 下游类型契约失真的情况挡在节点里（缺陷 D8）
        coerced = []
        for index, item in enumerate(items, start=1):
            if item_type == "object":
                if not isinstance(item, dict):
                    raise ValueError(f"第 {index} 个元素不是对象：{item!r}")
                coerced.append(item)
                continue
            if isinstance(item, (dict, list)):
                # array<string> 拿到对象/数组：`str()` 会产出 Python repr（单引号），
                # 下游拿到的是「看着像 JSON 其实不是 JSON」的字符串。宁可报错，
                # 也不要产出这种半真的数据（缺陷 D8）。
                raise ValueError(
                    f"第 {index} 个元素是{'对象' if isinstance(item, dict) else '数组'}，不是 {item_type}"
                )
            try:
                coerced.append(_coerce(item, item_type))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"第 {index} 个元素 {item!r} 无法转换为 {item_type}") from exc
        return coerced
    return str(value)


def _clamp(raw: Any, default: float) -> float:
    try:
        return max(1.0, min(float(raw), 600.0))
    except (TypeError, ValueError):
        return default


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(raw), hi))
    except (TypeError, ValueError):
        return default
