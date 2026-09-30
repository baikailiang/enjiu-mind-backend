"""
变量聚合 / 模板转换节点执行器。
"""
import json
import re
from typing import Any

from jinja2 import StrictUndefined, TemplateSyntaxError
from jinja2.exceptions import TemplateError
from jinja2.sandbox import SandboxedEnvironment

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_REF_INNER_RE = re.compile(r"^\{\{#([^#{}]+)#\}\}$")


class VariableAggregatorExecutor(NodeExecutor):
    """按优先级取第一个「存在且非 None」的上游变量。容忍缺失引用（这正是聚合的意义）。"""

    node_type = "variable_aggregator"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        refs = ctx.get("variables") or []
        tried: list[dict[str, Any]] = []
        chosen: Any = None
        chosen_ref: str | None = None
        chosen_node: str | None = None
        fallback: tuple[Any, str] | None = None  # 字面量兜底（按声明顺序取第一个）

        for raw in refs:
            ref_text = str(raw or "").strip()
            inner = _ref_inner(ref_text)
            if not inner:
                if fallback is None and raw is not None and raw != "":
                    fallback = (raw, f"literal:{ref_text}")
                continue
            found, value = ctx.pool.get_ref(inner)
            tried.append({"ref": ref_text, "found": found, "value": _preview(value)})
            if found and value is not None:
                chosen, chosen_ref = value, ref_text
                chosen_node = inner.split(".", 1)[0]
                break

        if chosen is None and fallback is not None:
            chosen, chosen_ref = fallback

        if chosen is None:
            raise ValueError(
                f"变量聚合节点 {ctx.node.id} 未命中任何变量（候选：{[str(r) for r in refs]}），"
                "请检查上游分支是否可能全部跳过"
            )

        if chosen_node:
            ctx.pool.set_source(ctx.node.id, chosen_node)

        return NodeExecutionResult(
            outputs={"output": chosen},
            metadata={"inputs": {"refs": [str(r) for r in refs]}, "tried": tried, "chosen": chosen_ref},
        )


class TemplateExecutor(NodeExecutor):
    """Jinja2 模板渲染。变量通过 variables: [{name, value}] 注入渲染上下文。"""

    node_type = "template"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        template = str(ctx.get("template") or "")
        declared = ctx.get("variables") or []
        context: dict[str, Any] = {}
        inputs_snapshot: dict[str, Any] = {}
        for item in declared:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            name = str(item["name"])
            if not name.isidentifier():
                raise ValueError(f"模板变量名 {name!r} 不是合法的标识符（节点 {ctx.node.id}）")
            value = ctx.resolve(item.get("value"))
            context[name] = value
            inputs_snapshot[name] = value

        # **必须用 SandboxedEnvironment，不能用裸 Environment。**
        # 模板内容完全由用户 DSL 提供，而这里跑在**引擎主进程内**（不是子进程），
        # 裸 Environment 下 `{{ cycler.__init__.__globals__.os.popen('id').read() }}`
        # 这类载荷可以直接执行任意 Python —— 能摸到 settings、数据库会话和全部租户数据，
        # 比 code 节点的子进程逃逸更危险（安全审计已复现并成功读出 .env）。
        # 沙箱会拦掉 `__class__`/`__globals__` 这类下划线属性访问。
        # 仍然保留 Jinja2 的完整模板能力（循环、过滤器、条件），因为产品对外承诺的就是
        # 「Jinja2 模板渲染文本」，不能为了安全把能力砍掉。
        env = SandboxedEnvironment(autoescape=False, undefined=StrictUndefined, enable_async=False)
        try:
            rendered = env.from_string(template).render(**context)
        except TemplateSyntaxError as exc:
            raise ClassifiedError(
                ErrorCode.TEMPLATE_SYNTAX_ERROR,
                f"模板语法错误：{exc.message}",
                suggestion="检查 Jinja2 表达式闭合（{{ }}、{% %}）与过滤器写法。",
            ) from exc
        except TemplateError as exc:
            raise ClassifiedError(
                ErrorCode.TEMPLATE_RENDER_ERROR,
                f"模板渲染失败：{exc}",
                suggestion="检查变量名是否与配置一致、undefined 值是否需要兜底。",
            ) from exc

        return NodeExecutionResult(
            outputs={"output": rendered},
            metadata={"inputs": inputs_snapshot},
        )


def _ref_inner(text: str) -> str | None:
    m = _REF_INNER_RE.match(text)
    return m.group(1).strip() if m else None


def _preview(value: Any, limit: int = 120) -> Any:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
        return text[:limit] + ("…" if len(text) > limit else "")
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value
