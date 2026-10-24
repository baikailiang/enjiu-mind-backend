"""技能包 Agent 执行的编排层：模型配置 → 协议闸门 → 工具集 → 循环 → 节点结果。

对外只暴露 `run_skill_agent()`，由 `executors/tool_call.py` 在
`execution_mode == "agent"` 分支调用。这里不碰 MCP、旧 REST、llm/script 两条
既有分支，也不改 `chat_completion` 与 `sandbox_service.run_files`。
"""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Any, Optional

from app.core.config import settings
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    TokenUsage,
)
from app.core.workflow_engine.executors.llm import LlmConfig, resolve_llm_config
from app.core.workflow_engine.sandbox_types import SandboxInputFile
from app.services import endpoint_router, sandbox_service

from .loop import run_agent
from .tools import (
    SkillToolbox,
    file_kind,
    input_manifest_entries,
    input_read_mode,
)

logger = logging.getLogger(__name__)

#: 节点总预算默认值（前端默认同值）；上限由引擎的 600s 兜底
DEFAULT_TOTAL_TIMEOUT = 180.0
#: 留给「写答案」的余量：预算内先停，别让引擎的 wait_for 抢先打断
BUDGET_MARGIN = 5.0
#: 轮次默认值与硬上限
DEFAULT_MAX_STEPS = 6
MAX_STEPS_LIMIT = 12
#: SKILL.md 进系统提示的上限（技能说明通常是几千字，超长部分截断提示）
MAX_BODY_CHARS = 12_000
#: 文件清单最多列多少条（超大技能包不至于把提示写爆）
MAX_MANIFEST_ENTRIES = 40


def _clamp_float(raw: Any, default: float, low: float, high: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _clamp_int(raw: Any, default: int, low: int, high: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _resolve_cfg(
    ctx: NodeExecutionContext, *, skill_name: str, skill_id: int
) -> LlmConfig:
    """节点没选模型时回落到本租户的默认模型（与 llm 模式同一条兜底逻辑）。

    为什么不抽成公共函数：`_execute_skill` 的 llm 分支已经把这段逻辑写在里面，
    为它抽函数等于改一条已经上线、有真机验证的分支；这里按同样口径复制一份，
    代价是十几行重复，换来的是两条分支互不影响。
    """
    provider = str(ctx.get("provider") or "")
    model = str(ctx.get("model") or "")
    api_base = str(ctx.get("api_base") or "")
    api_key = str(ctx.get("api_key") or "")
    model_type = str(ctx.get("model_type") or "llm").strip().lower()
    if model_type not in ("llm", "vlm"):
        # embedding / rerank 不能当对话模型（缺陷 Q5），否则会一路走到对话协议才炸
        raise ClassifiedError(
            ErrorCode.LLM_CONFIG_ERROR,
            f"技能 Agent 只能用对话模型执行，当前 model_type={model_type!r} 不是对话用途",
            suggestion=(
                "把节点的模型用途改成「大语言模型」或「视觉模型」；"
                "embedding / rerank 这类模型不能用来执行技能。"
            ),
            detail={"skill_id": skill_id, "model_type": model_type},
        )
    if not model:
        from app.services.ai_model_service import get_default_model

        from app.db.session import SessionLocal

        with SessionLocal() as db:  # type: ignore[call-arg]
            default_model = get_default_model(db, model_type, tenant_id=ctx.tenant_id)
            if default_model is not None and str(
                getattr(default_model, "api_key", "") or ""
            ).strip():
                provider = str(default_model.vendor or "") or provider
                model = str(default_model.model_name or "")
                api_base = api_base or str(default_model.api_base or "")
                api_key = api_key or str(default_model.api_key or "")
        if not model:
            raise ClassifiedError(
                ErrorCode.LLM_CONFIG_ERROR,
                f"技能包「{skill_name}」没有可用的执行模型：节点上没有选择模型，"
                "模型中心也没有把任何模型设为该用途的默认项",
                suggestion=(
                    "在节点的「执行模型」里选一个模型，或到「模型中心」"
                    "把某个模型设为默认后重试。"
                ),
                detail={"skill_id": skill_id, "model_type": model_type},
            )
    elif not provider:
        # 只填模型名、不填厂商 → 按名字回查模型中心的厂商（缺陷 E6），否则 provider
        # 会被归一成 "custom"，三元严格匹配查不到记录，报错变成误导性的「缺 API Key」
        from app.services.ai_model_service import resolve_registered_model

        from app.db.session import SessionLocal

        with SessionLocal() as db:  # type: ignore[call-arg]
            record = resolve_registered_model(
                db, model_type, tenant_id=ctx.tenant_id, model_name=model
            )
            if record is not None:
                provider = str(record.vendor or "")
                api_base = api_base or str(record.api_base or "")
                api_key = api_key or str(record.api_key or "")
    return resolve_llm_config(
        provider=provider,
        model=model,
        api_base=api_base,
        api_key=api_key,
        model_type=model_type,
        node_id=ctx.node.id,
        tenant_id=ctx.tenant_id,
    )


def _compat_cfg(cfg: LlmConfig) -> LlmConfig:
    """Agent 链路只走 OpenAI 兼容协议（tool calling 只有这条分支实现了）。"""
    endpoint = endpoint_router.classify(cfg.api_base)
    if endpoint.kind == endpoint_router.KIND_DASHSCOPE_NATIVE:
        compat = endpoint_router.to_compat_base(cfg.api_base)
        logger.info("技能 Agent：接口地址由 %s 改写为 %s（原生端点不支持 tool calling）", cfg.api_base, compat)
        return replace(cfg, api_base=compat)
    if endpoint.kind in (
        endpoint_router.KIND_ZHIPU,
        endpoint_router.KIND_VOLCES,
        endpoint_router.KIND_UNSET,
    ):
        raise ClassifiedError(
            ErrorCode.SKILL_AGENT_UNSUPPORTED_PROTOCOL,
            f"技能 Agent 执行不支持当前接口地址（{endpoint.kind}）：{cfg.api_base or '(未配置)'}",
            suggestion=(
                "选一个 OpenAI 兼容端点的模型；阿里云原生端点会自动改写成 "
                ".../compatible-mode/v1，智谱/火山请改用兼容端点。"
            ),
            detail={"kind": endpoint.kind, "model": cfg.model},
        )
    return cfg


def _manifest(files: dict[str, bytes], *, scripts_enabled: bool) -> str:
    if not files:
        return "（技能包里没有文件）"
    lines: list[str] = []
    for path in sorted(files)[:MAX_MANIFEST_ENTRIES]:
        size = len(files[path] or b"")
        kind = file_kind(path)
        if kind == "script":
            label = "脚本" + ("" if scripts_enabled else "（未启用）")
        else:
            label = "文本" if kind == "text" else "其他"
        lines.append(f"- {path}（{size} 字节，{label}）")
    if len(files) > MAX_MANIFEST_ENTRIES:
        lines.append(f"- …另有 {len(files) - MAX_MANIFEST_ENTRIES} 个文件，可用 list_skill_files 查看")
    return "\n".join(lines)


def _system_prompt(
    skill_name: str,
    body: str,
    files: dict[str, bytes],
    *,
    scripts_enabled: bool,
    input_manifest: Optional[dict[str, Any]] = None,
) -> str:
    text = body.strip()
    truncated = len(text) > MAX_BODY_CHARS
    if truncated:
        text = text[:MAX_BODY_CHARS] + "\n…（技能说明过长，已截断）"
    tool_rules = [
        "- 需要看某个文件的完整内容时用 read_skill_file；需要执行脚本时用 run_skill_script。",
        "- 脚本在没有网络的隔离沙箱里运行，不要尝试安装依赖或访问外部服务。",
        "- 可以分多步：先跑一个脚本、看输出，再决定下一步。",
        "- 拿到足够信息后直接给出最终答案，不要再调用工具。",
    ]
    input_entries = input_manifest_entries(input_manifest or {})
    if input_entries:
        tool_rules[:0] = [
            "- 本次节点收到的人上传文件用 list_input_files / read_input_file 查看；"
            "read_skill_file 只用于技能包内文件。",
            "- read_input_file 对文本直接返回，对 PDF/DOCX 自动提取正文，对图片调用已配置的视觉模型生成描述。"
            "如果工具返回“未配置视觉模型”，不要反复重试，直接说明无法读图或改用脚本。",
        ]
    if not scripts_enabled:
        tool_rules.insert(
            1, "- 本技能包未开启脚本执行：只能读取文件，不要把「执行脚本」写进答案。"
        )
    input_section = ""
    if input_entries:
        lines = []
        for name, meta in input_entries[:MAX_MANIFEST_ENTRIES]:
            mode = input_read_mode(meta)
            mode_text = {
                "text": "文本直读",
                "document": "文档提取",
                "image": "视觉描述",
            }.get(mode, "需脚本处理")
            lines.append(
                f"- {name}: {meta.get('path') or ''}"
                f"（{meta.get('kind') or '文件'}，{meta.get('content_type') or '未知类型'}，"
                f"{meta.get('size') or 0} 字节，{mode_text}）"
            )
        if len(input_entries) > MAX_MANIFEST_ENTRIES:
            lines.append(
                f"- …另有 {len(input_entries) - MAX_MANIFEST_ENTRIES} 个上传文件，可用 list_input_files 查看"
            )
        input_section = "\n\n# 上传的输入文件\n" + "\n".join(lines)
    return (
        f"你是技能「{skill_name}」的执行器。请严格按照下面的技能说明完成任务，"
        "不要执行技能说明之外的额外操作。\n\n"
        f"# 技能说明（SKILL.md）\n{text}\n\n"
        f"# 技能包文件\n{_manifest(files, scripts_enabled=scripts_enabled)}"
        f"{input_section}\n\n"
        "# 工具使用\n" + "\n".join(tool_rules) + "\n"
    )


async def run_skill_agent(
    ctx: NodeExecutionContext,
    *,
    skill_id: int,
    skill_name: str,
    files: dict[str, bytes],
    body: str,
    script_count: int,
    scripts_enabled: bool,
    input_text: str,
    input_files: Optional[list[SandboxInputFile]] = None,
    input_manifest: Optional[dict[str, Any]] = None,
) -> NodeExecutionResult:
    """执行一次技能 Agent，返回与 llm/script 模式同构的节点结果。"""
    total_timeout = _clamp_float(ctx.get("timeout"), DEFAULT_TOTAL_TIMEOUT, 10.0, 600.0)
    # 余量按比例收缩：固定扣 5s 时，timeout=10 的节点预算只剩 5s，用户看到的
    # 「模型在 3.2s 内没有返回」与他配的 10s 完全对不上（缺陷 Q8）。
    margin = min(BUDGET_MARGIN, max(1.0, total_timeout * 0.1))
    budget = max(1.0, total_timeout - margin)
    max_steps = _clamp_int(ctx.get("max_steps"), DEFAULT_MAX_STEPS, 2, MAX_STEPS_LIMIT)
    temperature = _clamp_float(ctx.get("temperature"), 0.2, 0.0, 2.0)
    raw_max_tokens = ctx.get("max_tokens")
    max_tokens: Optional[int] = (
        _clamp_int(raw_max_tokens, 2048, 256, 32_768) if raw_max_tokens else None
    )

    cfg = _compat_cfg(_resolve_cfg(ctx, skill_name=skill_name, skill_id=skill_id))
    # 以「包内确实有脚本文件」为准：script_count 是索引里的计数，历史包可能没刷新；
    # 全局开关再兜一层（管理员停用脚本执行时，agent 降级为只读，不报错）。
    has_scripts = script_count > 0 or any(file_kind(path) == "script" for path in files)
    run_scripts = bool(has_scripts and scripts_enabled and settings.SKILL_SCRIPT_ENABLED)
    if has_scripts and scripts_enabled and not settings.SKILL_SCRIPT_ENABLED:
        ctx.emit_log(
            "warn",
            "技能脚本执行已被管理员全局停用：本次 Agent 只能读文件，不会执行脚本",
        )

    def _open_session():
        return sandbox_service.open_session(
            files,
            timeout=budget + 10.0,
            kind="skill-agent",
            input_files=input_files,
            input_manifest=input_manifest,
            metadata={
                "tenant_id": str(ctx.tenant_id) if ctx.tenant_id is not None else "",
                "skill_id": str(skill_id),
            },
        )

    toolbox = SkillToolbox(
        files,
        scripts_enabled=run_scripts,
        session_factory=_open_session if run_scripts else None,
        deadline=time.monotonic() + budget,
        emit_log=ctx.emit_log,
        input_files=input_files,
        input_manifest=input_manifest,
        tenant_id=ctx.tenant_id,
    )

    started = time.monotonic()
    try:
        outcome = await run_agent(
            cfg=cfg,
            skill_name=skill_name,
            system_prompt=_system_prompt(
                skill_name,
                body,
                files,
                scripts_enabled=run_scripts,
                input_manifest=input_manifest,
            ),
            user_input=input_text,
            tools=toolbox.definitions(),
            toolbox=toolbox,
            max_steps=max_steps,
            total_timeout=budget,
            temperature=temperature,
            max_tokens=max_tokens,
            emit_log=ctx.emit_log,
        )
    finally:
        await toolbox.aclose()

    duration_ms = int((time.monotonic() - started) * 1000)
    steps = [step.to_dict() for step in outcome.steps]
    usage: TokenUsage = outcome.usage
    return NodeExecutionResult(
        outputs={
            "text": outcome.text,
            "structured": {
                "steps": steps,
                "tool_calls": len(steps),
                "turns": outcome.turns,
                "sandbox_id": outcome.sandbox_id,
            },
            "raw": {
                "usage": usage.to_dict(),
                "finish_reason": outcome.finish_reason,
            },
            "source": "skill",
            "name": skill_name,
        },
        metadata={
            "inputs": {
                "source": "skill",
                "execution_mode": "agent",
                "skill_id": skill_id,
                "skill_name": skill_name,
                "model": cfg.model,
                "max_steps": max_steps,
                "temperature": temperature,
                "input_chars": len(input_text),
                "input_file_count": len(input_files or []),
                "input_file_bytes": sum(len(item.data) for item in (input_files or [])),
                "input_file_names": [
                    name for name, _meta in input_manifest_entries(input_manifest or {})
                ],
                "timeout": total_timeout,
            },
            "script_count": script_count,
            "scripts_enabled": scripts_enabled,
            "turns": outcome.turns,
            "tool_calls": len(steps),
            "steps": steps,
            "sandbox_id": outcome.sandbox_id,
            "duration_ms": duration_ms,
            "token_usage": usage.to_dict(),
        },
        usage=usage,
    )
