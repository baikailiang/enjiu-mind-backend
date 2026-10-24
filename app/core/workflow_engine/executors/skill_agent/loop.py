"""技能包 Agent 主循环 —— 形态对齐 pi 的 AgentSession。

pi（github.com/earendil-works/pi）的循环是：系统提示里放技能说明 → 模型每轮
要么直接回答、要么发起 tool_call → 工具结果以 tool 消息回灌 → 直到模型不再
调工具。这里沿用同一形态，只把它的 `bash` 工具换成 OpenSandbox 里的脚本执行。

有意保留的 pi 做法：
- **工具失败也回灌**：脚本非零退出、路径不存在这类「模型自己能纠正」的错误，
  作为 tool 结果返回，让它换脚本/改参数，而不是一次失败就炸掉整条工作流。
- **最后一轮强制收口**：轮次用尽时用 `tool_choice="none"` 逼模型把已掌握的
  信息写成答案（pi 的 budget 收尾也是这个思路）。
- **步骤可观测**：每次工具调用都进 step 日志与 metadata，事后能复盘模型选了什么。

有意不做的（工作流节点用不上）：
- steering / follow-up / 会话压缩：节点是一次性执行，没有人中途插话。
- 自动重试：节点级重试由引擎的 max_retries 负责，这里再重试会重复烧 token。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import TokenUsage

from .llm_tools import ToolTurn, chat_with_tools
from .tools import MAX_RESULT_CHARS, ToolOutcome, SkillToolbox

#: 单次模型调用的上限（还会被剩余预算钳制）
MAX_CALL_TIMEOUT = 90.0
#: 这些错误属于「基础设施不可用」，连续两次就判定为不可恢复
INFRA_CODES = frozenset({
    ErrorCode.SANDBOX_UNAVAILABLE,
    ErrorCode.SANDBOX_TIMEOUT,
    ErrorCode.SANDBOX_CONFIG_ERROR,
})
#: 连续多少次基础设施类失败就放弃（一次抖动让模型换个脚本还能救，两次就不值得了）
MAX_INFRA_FAILURES = 2

#: 模型把「想调用的工具」写成正文时会留下的标记片段。最后一轮用 tool_choice="none"
#: 强制收口时，deepseek 一类模型会输出 `＜｜｜DSML｜｜ calls>` 这种东西；过去被当成
#: 最终答案返回，节点显示成功、下游拿到一段 XML（缺陷 Q1）。
PSEUDO_TOOL_MARKERS = (
    "｜dsml｜",
    "<｜｜dsml",
    "<tool_call",
    "</tool_call>",
    "<function=",
    "<function_call",
    "antml:invoke",
    "<|python_tag|>",
    '"tool_calls"',
)


def looks_like_tool_markup(text: str) -> bool:
    """正文里是否残留工具调用标记（不是自然语言答案）。

    判据取"标记片段"而不是任意尖括号：正常答案里出现 `<div>` 之类不算，
    只有这些明确的函数调用语法才算。
    """
    lowered = text.lower()
    return any(marker in lowered for marker in PSEUDO_TOOL_MARKERS)


@dataclass
class AgentStep:
    """一次工具调用的可观测记录（进 metadata，不进模型上下文）。"""

    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "arguments": self.arguments,
            "ok": self.ok,
            "detail": self.detail,
        }


@dataclass
class AgentOutcome:
    text: str
    steps: list[AgentStep]
    usage: TokenUsage
    turns: int
    finish_reason: Optional[str] = None
    sandbox_id: Optional[str] = None


def _tool_message_text(payload: dict[str, Any]) -> str:
    try:
        text = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps({"error": "工具结果无法序列化"}, ensure_ascii=False)
    if len(text) > MAX_RESULT_CHARS:
        # 保持合法 JSON：截断后的原文塞进 preview，模型仍能看到开头
        return json.dumps(
            {"truncated": True, "preview": text[:MAX_RESULT_CHARS]}, ensure_ascii=False
        )
    return text


def _step_detail(outcome: ToolOutcome) -> dict[str, Any]:
    payload = outcome.payload
    return {
        "ok": outcome.ok,
        "exit_code": payload.get("exit_code"),
        "duration_ms": payload.get("duration_ms"),
        "error": payload.get("error"),
    }


def _summarize_call(name: str, arguments: dict[str, Any]) -> str:
    if name == "run_skill_script":
        path = arguments.get("path") or ""
        args = arguments.get("args") or []
        suffix = f" {' '.join(str(a) for a in args)}" if args else ""
        text = f"{name}({path}{suffix})"
    elif name == "read_skill_file":
        text = f"{name}({arguments.get('path') or ''})"
    else:
        text = name
    return text if len(text) <= 120 else text[:120] + "…"


async def run_agent(
    *,
    cfg: Any,
    skill_name: str,
    system_prompt: str,
    user_input: str,
    tools: list[dict[str, Any]],
    toolbox: SkillToolbox,
    max_steps: int,
    total_timeout: float,
    temperature: float = 0.2,
    max_tokens: Optional[int] = None,
    emit_log: Callable[..., None] = lambda *args, **kwargs: None,
    chat: Callable[..., Awaitable[ToolTurn]] = chat_with_tools,
    clock: Callable[[], float] = time.monotonic,
) -> AgentOutcome:
    """跑完一次技能 Agent，返回最终答案与轨迹。

    `chat` / `clock` 可注入（测试用剧本式假模型，不联网、不睡表）。
    """
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_input},
    ]
    usage = TokenUsage()
    steps: list[AgentStep] = []
    infra_failures = 0
    deadline = clock() + max(1.0, total_timeout)
    last_finish: Optional[str] = None
    emit_log("info", f"技能「{skill_name}」Agent 执行开始：最多 {max_steps} 轮，预算 {total_timeout:g}s")

    for turn_index in range(1, max_steps + 1):
        remaining = deadline - clock()
        if remaining <= 1.0:
            raise ClassifiedError(
                ErrorCode.NODE_TIMEOUT,
                f"技能「{skill_name}」Agent 执行超出总预算（{total_timeout:g}s），"
                f"已用 {turn_index - 1} 轮",
                suggestion="增大节点「超时」，或减少最大轮次、缩短技能输入与技能说明。",
                detail={"turns": turn_index - 1, "steps": len(steps)},
                usage=usage,
            )
        is_last = turn_index == max_steps
        turn = await chat(
            cfg,
            messages,
            tools,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=max(1.0, min(remaining, MAX_CALL_TIMEOUT)),
            tool_choice="none" if is_last else "auto",
        )
        usage.prompt_tokens += turn.usage.prompt_tokens
        usage.completion_tokens += turn.usage.completion_tokens
        last_finish = turn.finish_reason or last_finish

        if not turn.tool_calls:
            text = (turn.content or "").strip()
            if looks_like_tool_markup(text):
                # 模型把工具调用写成了文本标记：既不是答案，也不能原样交给下游
                if is_last:
                    raise ClassifiedError(
                        ErrorCode.LLM_EMPTY_RESPONSE,
                        f"技能「{skill_name}」最后一轮输出了工具调用标记而不是答案"
                        f"（{turn_index} 轮 / {len(steps)} 次工具调用）",
                        suggestion=(
                            "提高节点的「最大轮次」让模型有足够轮数完成工具调用；"
                            "或把执行方式改成「模型执行」（只读 SKILL.md，不调用脚本）。"
                        ),
                        detail={
                            "turns": turn_index,
                            "steps": len(steps),
                            "suspected_tool_markup": True,
                        },
                        usage=usage,
                    )
                emit_log(
                    "warn",
                    f"模型第 {turn_index} 轮输出了工具调用标记，已要求它直接作答",
                )
                messages.append({"role": "assistant", "content": text})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "不要输出任何工具调用标记、DSML 或 XML 片段。"
                            "请基于已有信息，直接用自然语言给出最终答案。"
                        ),
                    }
                )
                continue
            if not text:
                truncated = (turn.finish_reason or "") == "length"
                raise ClassifiedError(
                    ErrorCode.LLM_EMPTY_RESPONSE,
                    f"技能「{skill_name}」执行后模型没有返回内容"
                    f"（finish_reason={turn.finish_reason or 'unknown'}）"
                    + ("：输出被 max_tokens 截断，推理过程先耗尽了预算" if truncated else ""),
                    suggestion=(
                        "把节点的「最大输出 token」调大（该技能实测需要 ≥2048）；"
                        "若仍为空，缩短技能说明或换一个指令跟随更好的模型。"
                        if truncated
                        else "检查模型配置；若技能说明很长，尝试缩短或换一个指令跟随更好的模型。"
                    ),
                    detail={
                        "turns": turn_index,
                        "steps": len(steps),
                        "finish_reason": turn.finish_reason,
                    },
                    usage=usage,
                )
            emit_log(
                "info",
                f"技能「{skill_name}」Agent 执行完成：{turn_index} 轮 / {len(steps)} 次工具调用",
            )
            return AgentOutcome(
                text=text,
                steps=steps,
                usage=usage,
                turns=turn_index,
                finish_reason=last_finish,
                sandbox_id=toolbox.sandbox_id,
            )

        if is_last:
            # 已经要求 tool_choice="none" 仍然要调工具：不再执行。
            # 但如果这一轮同时给了正文（部分模型会「边答边想再调」），就用它收口，
            # 别把已经写出来的答案丢掉 —— 除非这段正文其实是工具调用标记。
            text = (turn.content or "").strip()
            if text and looks_like_tool_markup(text):
                raise ClassifiedError(
                    ErrorCode.LLM_EMPTY_RESPONSE,
                    f"技能「{skill_name}」最后一轮输出了工具调用标记而不是答案"
                    f"（{turn_index} 轮 / {len(steps)} 次工具调用）",
                    suggestion=(
                        "提高节点的「最大轮次」让模型有足够轮数完成工具调用；"
                        "或把执行方式改成「模型执行」（只读 SKILL.md，不调用脚本）。"
                    ),
                    detail={
                        "turns": turn_index,
                        "steps": len(steps),
                        "suspected_tool_markup": True,
                    },
                    usage=usage,
                )
            if text:
                emit_log(
                    "warn",
                    f"技能「{skill_name}」最后一轮仍请求工具，已按正文收口（未执行）",
                )
                return AgentOutcome(
                    text=text,
                    steps=steps,
                    usage=usage,
                    turns=turn_index,
                    finish_reason=last_finish,
                    sandbox_id=toolbox.sandbox_id,
                )
            break

        messages.append(
            {
                "role": "assistant",
                "content": turn.content or "",
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments},
                    }
                    for call in turn.tool_calls
                ],
            }
        )

        for call in turn.tool_calls:
            arguments, arg_error = call.parsed_arguments()
            if arg_error:
                outcome = ToolOutcome({"error": arg_error}, ok=False)
            else:
                try:
                    outcome = await toolbox.execute(call.name, arguments)
                except ClassifiedError as exc:
                    if exc.code in INFRA_CODES:
                        infra_failures += 1
                        if infra_failures >= MAX_INFRA_FAILURES:
                            raise ClassifiedError(
                                exc.code,
                                exc.message,
                                suggestion=exc.suggestion,
                                detail=exc.detail,
                                usage=usage,
                            ) from exc
                    outcome = ToolOutcome(
                        {"error": f"{exc.code}: {exc.message}"}, ok=False
                    )
            steps.append(
                AgentStep(
                    tool=call.name,
                    arguments=arguments,
                    ok=outcome.ok,
                    detail=_step_detail(outcome),
                )
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": _tool_message_text(outcome.payload),
                }
            )
            status = "成功" if outcome.ok else "失败"
            detail = outcome.payload
            extra = ""
            if isinstance(detail.get("exit_code"), int):
                extra = f"，exit {detail['exit_code']}"
            if detail.get("duration_ms"):
                extra += f"，{detail['duration_ms']}ms"
            emit_log(
                "info" if outcome.ok else "warn",
                f"第 {turn_index} 轮 · {_summarize_call(call.name, arguments)} → {status}{extra}",
            )

    raise ClassifiedError(
        ErrorCode.SKILL_AGENT_MAX_STEPS,
        f"技能「{skill_name}」在 {max_steps} 轮内没有给出答案（一直调用工具）",
        suggestion=(
            "调大「最大轮次」；或让技能说明更明确（说明用哪个脚本、参数怎么给）；"
            "也可以在节点输入里直接指定要执行的脚本。"
        ),
        detail={"max_steps": max_steps, "steps": [step.to_dict() for step in steps]},
        usage=usage,
    )
