"""能力调用节点：调用项目内的 MCP 工具或技能包。

新配置：
{
    "source": "mcp",
    "server_id": 16,              # MCP 服务器
    "tool_id": 103,              # 已同步的 RegisteredTool
    "arguments": {"repoName": "{{#start_1.repo#}}"},
    "timeout": 30
}

或：

{
    "source": "skill",
    "skill_id": 32,              # 已启用的技能包
    "execution_mode": "agent",   # llm / script / agent（缺省 llm）
    "input": "{{#start_1.query#}}",
    "file_inputs": [             # 仅 script：上传文件复制到 /workspace/inputs/
        {"name": "doc", "value": "{{#start_1.doc#}}"}
    ],
    "provider": "...", "model": "...", "model_type": "llm",
    "temperature": 0.2, "max_tokens": 2048, "max_steps": 6, "timeout": 180
}

三种执行方式：
- `llm`：只把 SKILL.md 正文作为系统指令交给模型，不执行脚本、不读其他文件；
- `script`：执行节点里**指定**的那个脚本，stdin 收输入，产物是 stdout；
  `file_inputs` 里的文件写到 `/workspace/inputs/`，元数据与路径写到同目录的
  `manifest.json`，脚本自行读取；
- `agent`：模型读完 SKILL.md 后**自己决定**读哪个文件、跑哪个脚本（沙箱执行），
  多轮循环到给出答案为止，见 `executors/skill_agent/`。
旧的无 source 配置仍按原 REST 工具方式执行，避免历史工作流失效。
"""
import asyncio
import base64
import json
import shlex
import time
from types import SimpleNamespace
from typing import Any, Optional

import httpx

from app.core.config import settings
from app.core.workflow_engine import asset_materializer
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
    TokenUsage,
)
from app.services import sandbox_service

_MAX_BODY_BYTES = 10 * 1024 * 1024

#: MCP 客户端错误码 → (工作流错误码, 建议)。过去除超时外一律归
#: TOOL_RESPONSE_PARSE_ERROR，于是「工具拒收参数」「连不上服务器」「transport
#: 配错」统统显示成「能力返回的内容无法解析」：用户照着提示去查序列化/网络，
#: 而真正要改的是节点入参或服务器连接配置。
_MCP_ERROR_MAP: dict[str, tuple[str, str]] = {
    "MCP_TIMEOUT": (
        ErrorCode.TOOL_TIMEOUT_ERROR,
        "增大节点的超时时间；或先在技能页的 MCP 列表中测试连接/立即同步。",
    ),
    # 工具**已收到调用**并返回 isError：绝大多数是入参不合 inputSchema
    # （格式/枚举/必填/取值范围），少数是工具内部业务失败。归「参数不合法」，
    # 且是确定性失败（同参数重试还是同一条报错），不自动重试。
    "MCP_TOOL_ERROR": (
        ErrorCode.TOOL_INVALID_REQUEST,
        "工具已收到调用但返回了错误，多为入参不符合 inputSchema："
        "按报错正文修正节点 arguments（格式、枚举、必填项、取值范围）后重试。",
    ),
    "MCP_URL_BLOCKED": (
        ErrorCode.TOOL_INVALID_REQUEST,
        "服务器地址被安全策略拦下：改用可访问的公网地址；"
        "内网自建 MCP 需设置环境变量 URL_ALLOW_PRIVATE_HOSTS=true。",
    ),
    "MCP_CONFIG_INVALID": (
        ErrorCode.TOOL_INVALID_REQUEST,
        "服务器连接配置不完整：在技能页的 MCP 列表中补全 "
        "transport / url / command / args，然后重新同步工具。",
    ),
    "MCP_SDK_MISSING": (
        ErrorCode.TOOL_INVALID_REQUEST,
        "服务端缺少 MCP SDK 依赖（pip install mcp），补装后重启服务。",
    ),
    "MCP_CONNECT_ERROR": (
        ErrorCode.HTTP_CONNECTION_ERROR,
        "连不上 MCP 服务器：确认地址可达、进程已启动、headers 鉴权有效；"
        "网络抖动可开启节点重试。",
    ),
}

#: 未登记的错误码退回「响应解析」语义（例如工具只返回了非文本内容）
_MCP_DEFAULT_ERROR: tuple[str, str] = (
    ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
    "先在技能页的 MCP 列表中测试连接/立即同步；参数类型需与工具 inputSchema 一致。",
)


class ToolCallExecutor(NodeExecutor):
    node_type = "tool_call"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        source = str(ctx.get("source") or "").strip().lower()
        if source == "mcp":
            return await self._execute_mcp(ctx)
        if source == "skill":
            return await self._execute_skill(ctx)
        if source:
            raise ClassifiedError(
                ErrorCode.TOOL_INVALID_REQUEST,
                f"能力调用节点 {ctx.node.id} 的来源不支持：{source!r}",
                suggestion=(
                    "来源只能是 mcp 或 skill。若这是早期配置的 REST 工具，"
                    "请**删除 source 字段**（而不是填 \"rest\"）——不填 source 才走旧版 REST 分支。"
                ),
                detail={"source": source},
            )
        # 兼容历史配置：没有 source 时继续走原来的 REST 工具调用
        return await self._execute_legacy_http(ctx)

    # ── MCP ─────────────────────────────────────────────────────────────

    async def _execute_mcp(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        from app.models.mcp import TOOL_SOURCE_MCP, McpServer, RegisteredTool

        server_id = _positive_int(ctx.get("server_id"), "server_id", ctx.node.id)
        tool_id = _positive_int(ctx.get("tool_id"), "tool_id", ctx.node.id)
        from app.db.session import SessionLocal

        with SessionLocal() as db:  # type: ignore[call-arg]
            server = db.get(McpServer, server_id)
            if server is None or server.tenant_id != ctx.tenant_id:
                raise _tool_config_error(
                    ctx, "MCP 服务器不存在或不属于当前租户", "请重新选择一个可用的 MCP 服务器"
                )
            if not server.is_enabled:
                raise _tool_config_error(
                    ctx, f"MCP 服务器「{server.name}」已停用", "请先在技能页的 MCP 列表中启用它"
                )
            tool = db.get(RegisteredTool, tool_id)
            if (
                tool is None
                or tool.mcp_server_id != server.id
                or tool.source_type != TOOL_SOURCE_MCP
                or not tool.is_active
                # 租户校验与 server 侧同口径（缺陷 Q3）：否则一条挂在当前服务器下、
                # 但属于别的租户的工具行可以被本租户节点直接调用
                or (
                    getattr(tool, "tenant_id", None) is not None
                    and ctx.tenant_id is not None
                    and int(getattr(tool, "tenant_id")) != int(ctx.tenant_id)
                )
            ):
                raise _tool_config_error(
                    ctx, "MCP 工具不存在、已失效或不属于当前服务器", "请重新同步服务器后选择工具"
                )
            server_name = server.name
            tool_name = tool.name
            original_name = tool.original_name or tool.name.split("__", 1)[-1]
            try:
                schema = json.loads(tool.input_schema or "{}")
            except (TypeError, ValueError):
                schema = {}
            if not isinstance(schema, dict):
                schema = {}
            # 复制连接配置，避免网络调用期间继续占用请求 Session
            server_snapshot = SimpleNamespace(
                id=server.id,
                name=server.name,
                transport=server.transport,
                url=server.url,
                command=server.command,
                args=server.args,
                headers=server.headers,
                auth_type=server.auth_type,
                is_enabled=server.is_enabled,
            )

        arguments = ctx.resolve_config(ctx.get("arguments") or {})
        if not isinstance(arguments, dict):
            raise _tool_config_error(ctx, "MCP 工具参数必须是对象", "请重新配置工具参数")
        arguments = _coerce_arguments(arguments, schema, ctx.node.id)

        timeout = _timeout(ctx.get("timeout"), default=30.0)
        started = time.monotonic()
        try:
            from app.services import mcp_client

            # 外层再套一层截止时间：连接（尤其是 stdio 拉起进程）也计入节点超时，
            # 否则「超时 30s」只约束 tools/call，连接卡住时节点会一直挂着。
            # 用 wait 而不是 wait_for：wait_for 会**等被取消的任务真正退出**，而
            # stdio 会话拆除可能再花几秒，于是节点实际耗时是配置值的 2 倍以上
            # （缺陷 DEF-02）。这里超时即刻返回，拆除留给后台任务。
            result = await _await_with_deadline(
                mcp_client.call_tool(
                    server_snapshot, original_name, arguments, timeout=timeout
                ),
                timeout,
            )
        except asyncio.TimeoutError as exc:
            raise ClassifiedError(
                ErrorCode.TOOL_TIMEOUT_ERROR,
                f"MCP 工具调用超时（{timeout:g}s，含连接）：{original_name}",
                suggestion="增大节点的超时时间；或先在技能页的 MCP 列表中测试连接/立即同步。",
                detail={"server": server_name, "tool": original_name, "timeout": timeout},
            ) from exc
        except mcp_client.McpClientError as exc:
            code, suggestion = _MCP_ERROR_MAP.get(exc.code, _MCP_DEFAULT_ERROR)
            # 服务端返回的具体原因（超上限 / enum 越界 / 需要交互…）过去被整段丢弃，
            # 三种截然不同的失败给的是同一句话（缺陷 DEF-03）。这里把正文透出。
            reason = _mcp_error_text(exc)
            # 参数被工具拒收时，报错正文往往就是最精确的定位信息（例如
            # `Invalid repoName format: "你好"`），不再用「调用失败」盖住它。
            if code == ErrorCode.TOOL_INVALID_REQUEST and reason:
                message = f"MCP 工具 {original_name} 拒绝了本次调用：{reason}"
            else:
                message = f"MCP 工具调用失败：{exc}" + (f"：{reason}" if reason else "")
            raise ClassifiedError(
                code,
                message,
                suggestion=suggestion,
                detail={
                    "server": server_name,
                    "tool": original_name,
                    "code": exc.code,
                    "arguments": arguments,
                    "mcp_content": reason,
                },
            ) from exc

        content = result.get("content") or []
        text_parts = [
            str(item.get("text"))
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        text = "\n".join(text_parts)
        structured = result.get("structured") or {}
        if not text and structured:
            text = json.dumps(structured, ensure_ascii=False)
        non_text_types = [
            str(item.get("type"))
            for item in content
            if isinstance(item, dict) and not isinstance(item.get("text"), str)
        ]
        if not text:
            # 只有图片 / 二进制 resource 这类非文本块时，过去记 succeeded + 空 text，
            # 下游拿到一个"成功但完全空"的结果（缺陷 DEF-05 B11）。这里明确失败。
            raise ClassifiedError(
                ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                f"MCP 工具 {original_name} 只返回了非文本内容"
                f"（{', '.join(sorted(set(non_text_types))) or '空'}），没有可用的文本输出",
                suggestion=(
                    "该工具不适合作为文本节点使用；如确需处理图片/二进制，"
                    "请改用能输出文本的工具，或在下游消费 outputs.raw 中的内容块。"
                ),
                detail={
                    "server": server_name,
                    "tool": original_name,
                    "non_text_blocks": sorted(set(non_text_types)),
                },
            )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return NodeExecutionResult(
            outputs={
                "text": text,
                "structured": structured,
                "raw": content,
                "source": "mcp",
                "name": tool_name,
            },
            metadata={
                "inputs": {
                    "source": "mcp",
                    "server_id": server_id,
                    "server_name": server_name,
                    "tool_id": tool_id,
                    "tool_name": original_name,
                    # 解析后的实参值（缺陷 DEF-07）：只有 keys 时，变量注入成什么
                    # 无法事后核查；敏感键仍由落库前的脱敏处理
                    "arguments": arguments,
                    "argument_keys": sorted(arguments.keys()),
                    "timeout": timeout,
                },
                "non_text_blocks": sorted(set(non_text_types)),
                "duration_ms": elapsed_ms,
            },
        )

    # ── Skill ───────────────────────────────────────────────────────────

    async def _execute_skill(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        skill_id = _positive_int(ctx.get("skill_id"), "skill_id", ctx.node.id)
        execution_mode = str(ctx.get("execution_mode") or "llm").strip().lower()
        if execution_mode not in ("llm", "script", "agent"):
            raise _tool_config_error(
                ctx,
                f"技能执行方式不支持：{execution_mode!r}",
                "执行方式只能是 llm（交给模型）、script（运行脚本）或 agent（模型自主调用脚本）。",
            )
        model_type = str(ctx.get("model_type") or "llm").strip().lower()
        if execution_mode in ("llm", "agent") and model_type not in ("llm", "vlm"):
            # embedding / rerank 这类用途的模型不能当对话模型：模型中心里它们有
            # 默认记录，过去会被 `get_default_model` 取到，再走对话协议调用，
            # 最终兜成 INTERNAL_ERROR（缺陷 Q5）。这里提前给出可读的配置错误。
            raise ClassifiedError(
                ErrorCode.LLM_CONFIG_ERROR,
                f"技能包节点只能用对话模型执行，当前 model_type={model_type!r} 不是对话用途",
                suggestion=(
                    "把节点的模型用途改成「大语言模型」或「视觉模型」；"
                    "embedding / rerank 这类模型不能用来执行技能。"
                ),
                detail={"model_type": model_type},
            )
        raw_input = ctx.resolve_config({"input": ctx.get("input") or ""})
        skill_input = str(raw_input.get("input") or "").strip()
        if execution_mode in ("llm", "agent") and not skill_input:
            raise _tool_config_error(
                ctx, "技能输入为空", "请填写技能输入，或引用上游变量（如 {{#start_1.query#}}）"
            )
        configured_files = ctx.get("file_inputs") or []
        if configured_files and execution_mode not in ("script", "agent"):
            raise _tool_config_error(
                ctx,
                "文件输入仅支持脚本执行或 Agent 执行",
                "切换到「脚本执行 / Agent 执行」，或清空文件输入后再使用模型执行。",
            )
        skill_input_files: list[sandbox_service.SandboxInputFile] = []
        skill_manifest: Optional[dict[str, Any]] = None
        skill_input_bytes = 0
        if execution_mode in ("script", "agent") and configured_files:
            resolved_files = ctx.resolve_config({"file_inputs": configured_files})
            materialized = await asyncio.to_thread(
                asset_materializer.materialize_named_inputs,
                resolved_files.get("file_inputs"),
                tenant_id=ctx.tenant_id,
                workflow_id=ctx.workflow_id,
            )
            skill_input_files = materialized.files
            skill_manifest = materialized.value
            skill_input_bytes = materialized.total_bytes
            if skill_input_files:
                ctx.emit_log(
                    "info",
                    f"已复制 {len(skill_input_files)} 个文件到沙箱 "
                    f"{asset_materializer.INPUT_DIR}（合计 {skill_input_bytes // 1024}KB）",
                )

        from app.db.session import SessionLocal
        from app.models.skill_pack import SKILL_STATUS_ENABLED, SkillPack

        with SessionLocal() as db:  # type: ignore[call-arg]
            pack = db.get(SkillPack, skill_id)
            if pack is None or pack.tenant_id != ctx.tenant_id:
                raise _tool_config_error(
                    ctx, "技能包不存在或不属于当前租户", "请重新选择一个可用的技能包"
                )
            if pack.status != SKILL_STATUS_ENABLED:
                raise _tool_config_error(
                    ctx, f"技能包「{pack.display_name or pack.name}」未启用", "请先在技能页启用它"
                )
            skill_name = pack.display_name or pack.name
            script_count = pack.script_count
            scripts_enabled = bool(pack.scripts_enabled)
            storage_prefix = pack.storage_prefix
            pack_name = pack.name
            pack_tenant = pack.tenant_id

            # Agent 模式要先拿到整包文件与 SKILL.md：文件用于工具读/执行，
            # SKILL.md 进系统提示。全部在这里（会话内）准备好，退出 with 之后再
            # 跑多轮循环 —— 否则一次 180s 的 Agent 会全程占着数据库连接。
            agent_files: Optional[dict[str, bytes]] = None
            agent_body = ""
            if execution_mode == "agent":
                if script_count > 0 and not scripts_enabled:
                    raise ClassifiedError(
                        ErrorCode.SKILL_SCRIPT_DISABLED,
                        f"技能包「{skill_name}」的脚本开关未开启",
                        suggestion=(
                            "Agent 执行要能调用包内脚本：到「技能包」页打开脚本开关，"
                            "或把执行方式改成「模型执行」（只读 SKILL.md）。"
                        ),
                        detail={"skill_id": skill_id},
                    )
                from app.services.skill_pack_service import load_pack_files

                try:
                    agent_files = await asyncio.to_thread(load_pack_files, db, pack)
                except Exception as exc:  # noqa: BLE001
                    raise ClassifiedError(
                        ErrorCode.SANDBOX_CONFIG_ERROR,
                        f"读取技能包「{skill_name}」文件失败：{exc}",
                        suggestion="检查对象存储与技能包完整性后重试。",
                        detail={"skill_id": skill_id},
                    ) from exc
                try:
                    agent_body = await asyncio.to_thread(
                        _load_skill_body, pack_tenant, pack_name, storage_prefix
                    )
                except Exception as exc:  # noqa: BLE001
                    raise ClassifiedError(
                        ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                        f"读取技能「{skill_name}」的 SKILL.md 失败：{exc}",
                        suggestion="确认对象存储可用，或重新导入/保存该技能包。",
                        detail={"skill_id": skill_id},
                    ) from exc
                if not agent_body:
                    raise ClassifiedError(
                        ErrorCode.TOOL_INVALID_REQUEST,
                        f"技能「{skill_name}」的 SKILL.md 为空",
                        suggestion="在技能详情中检查 SKILL.md 内容后重试。",
                        detail={"skill_id": skill_id},
                    )

            if execution_mode == "script":
                if not settings.SKILL_SCRIPT_ENABLED:
                    raise ClassifiedError(
                        ErrorCode.SKILL_SCRIPT_DISABLED,
                        "技能脚本执行已被管理员全局停用",
                        suggestion="联系管理员开启 SKILL_SCRIPT_ENABLED，或改用技能包模型执行模式。",
                    )
                if not scripts_enabled:
                    raise ClassifiedError(
                        ErrorCode.SKILL_SCRIPT_DISABLED,
                        f"技能包「{skill_name}」的脚本开关未开启",
                        suggestion="先到「技能包」页打开该技能的脚本开关，再重试。",
                        detail={"skill_id": skill_id},
                    )
                script_path = str(ctx.get("script_path") or "").strip()
                if not script_path:
                    raise ClassifiedError(
                        ErrorCode.SKILL_SCRIPT_NOT_FOUND,
                        f"技能包「{skill_name}」未选择要执行的脚本",
                        suggestion="在节点中选择技能包内的脚本文件。",
                        detail={"skill_id": skill_id},
                    )
                from app.services.skill_pack_service import load_pack_files

                try:
                    files = load_pack_files(db, pack)
                except Exception as exc:  # noqa: BLE001
                    raise ClassifiedError(
                        ErrorCode.SANDBOX_CONFIG_ERROR,
                        f"读取技能包「{skill_name}」文件失败：{exc}",
                        suggestion="检查对象存储与技能包完整性后重试。",
                        detail={"skill_id": skill_id},
                    ) from exc
                normalized, interpreter = sandbox_service.validate_script_files(
                    files, script_path
                )
                raw_args = str(ctx.get("script_args") or "").strip()
                try:
                    script_args = shlex.split(raw_args) if raw_args else []
                except ValueError as exc:
                    raise ClassifiedError(
                        ErrorCode.SKILL_SCRIPT_NOT_FOUND,
                        f"脚本参数解析失败：{exc}",
                        suggestion="参数按 shell 引号规则填写，例如 `-` 或 `--title \"周报\"`。",
                    ) from exc
                if len(script_args) > 32 or any(
                    len(arg) > 500 or "\x00" in arg for arg in script_args
                ):
                    raise ClassifiedError(
                        ErrorCode.SKILL_SCRIPT_NOT_FOUND,
                        "脚本参数过多或过长",
                        suggestion="参数最多 32 个、单个不超过 500 字符。",
                    )
                timeout = _timeout(ctx.get("timeout"), default=120.0)
                # 固定 shell 片段只负责重定向 stdin；脚本路径和参数都以位置参数传入，
                # 不做字符串插值，避免命令注入。
                command = [
                    "sh", "-c",
                    'script="$1"; shift; exec "$0" "$script" "$@" < /workspace/.enjiu_input',
                    interpreter,
                    f"/workspace/{normalized}",
                    *script_args,
                ]
            else:
                timeout = _timeout(ctx.get("timeout"), default=120.0)

        if execution_mode == "script":
            result = await sandbox_service.run_files(
                files,
                command,
                timeout=timeout,
                kind="skill",
                input_text=skill_input,
                input_files=skill_input_files,
                input_manifest=skill_manifest,
                metadata={
                    "tenant_id": str(ctx.tenant_id) if ctx.tenant_id is not None else "",
                    "skill_id": str(skill_id),
                    "script": normalized,
                },
            )
            if result.exit_code not in (0, None) or result.error_name:
                detail = (result.stderr or result.error_message or "").strip()[:800]
                raise ClassifiedError(
                    ErrorCode.SKILL_SCRIPT_FAILED,
                    f"技能脚本「{normalized}」执行失败（退出码 {result.exit_code}）"
                    + (f"：{detail}" if detail else ""),
                    suggestion=(
                        "查看运行详情中的 stderr；确认脚本依赖已包含在沙箱镜像中，"
                        "并且脚本不依赖被默认拒绝的网络。"
                    ),
                    detail={
                        "skill_id": skill_id,
                        "script": normalized,
                        "sandbox_id": result.sandbox_id,
                        "exit_code": result.exit_code,
                        # 真实 traceback 与 stdout 一并落进 detail（缺陷 Q2）：
                        # 只给一句「CommandExecError: 1」用户没法改脚本
                        "stdout": (result.stdout or "")[:2000],
                        "stderr": (result.stderr or "")[:4000],
                    },
                )
            return NodeExecutionResult(
                outputs={
                    "text": result.stdout.strip(),
                    "structured": {
                        "exit_code": result.exit_code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                        "script": normalized,
                        "sandbox_id": result.sandbox_id,
                        "truncated": result.truncated,
                    },
                    "raw": {
                        "exit_code": result.exit_code,
                        "stderr": result.stderr,
                        "sandbox_id": result.sandbox_id,
                        "duration_ms": result.duration_ms,
                    },
                    "source": "skill",
                    "name": skill_name,
                },
                metadata={
                    "inputs": {
                        "source": "skill",
                        "execution_mode": "script",
                        "skill_id": skill_id,
                        "skill_name": skill_name,
                        "script_path": normalized,
                        "script_args": script_args,
                        "input_chars": len(skill_input),
                        "input_file_count": len(skill_input_files),
                        "input_file_bytes": skill_input_bytes,
                        "input_file_names": list((skill_manifest or {}).keys()),
                        "timeout": timeout,
                        "sandbox_id": result.sandbox_id,
                        "exit_code": result.exit_code,
                    },
                    "script_count": script_count,
                    "scripts_enabled": scripts_enabled,
                    "execution_backend": "opensandbox",
                    "duration_ms": result.duration_ms,
                    "output_truncated": result.truncated,
                },
            )

        if execution_mode == "agent":
            from app.core.workflow_engine.executors.skill_agent import run_skill_agent

            return await run_skill_agent(
                ctx,
                skill_id=skill_id,
                skill_name=skill_name,
                files=agent_files or {},
                body=agent_body,
                script_count=script_count,
                scripts_enabled=scripts_enabled,
                input_text=skill_input,
                input_files=skill_input_files,
                input_manifest=skill_manifest,
            )

        try:
            body = await asyncio.to_thread(
                _load_skill_body, pack_tenant, pack_name, storage_prefix
            )
        except Exception as exc:  # noqa: BLE001
            raise ClassifiedError(
                ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                f"读取技能「{skill_name}」的 SKILL.md 失败：{exc}",
                suggestion="确认对象存储可用，或重新导入/保存该技能包。",
                detail={"skill_id": skill_id},
            ) from exc
        if not body:
            raise ClassifiedError(
                ErrorCode.TOOL_INVALID_REQUEST,
                f"技能「{skill_name}」的 SKILL.md 为空",
                suggestion="在技能详情中检查 SKILL.md 内容后重试。",
                detail={"skill_id": skill_id},
            )

        from app.core.workflow_engine.executors.llm import (
            chat_completion,
            resolve_llm_config,
        )

        provider = str(ctx.get("provider") or "")
        model = str(ctx.get("model") or "")
        api_base = str(ctx.get("api_base") or "")
        api_key = str(ctx.get("api_key") or "")
        if not model:
            # 技能包的语义是「选技能 + 填输入」，模型属于平台能力而非业务参数，
            # 所以节点没选模型时回落到本租户（其次平台级）该用途下的默认模型，
            # 而不是直接判成配置错误。provider 与 model 成对取自同一条记录，
            # 避免出现「厂商取默认、模型名取另一家」的错配组合。
            from app.services.ai_model_service import get_default_model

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
            # 只填了模型名、没填厂商时按名字回查模型中心（缺陷 E6）：否则 provider
            # 被归一成 "custom"，三元严格匹配永远查不到记录，报错会变成误导性的
            # 「缺少 API Key」，而用户明明已经填了模型。
            from app.services.ai_model_service import resolve_registered_model

            with SessionLocal() as db:  # type: ignore[call-arg]
                record = resolve_registered_model(
                    db, model_type, tenant_id=ctx.tenant_id, model_name=model
                )
                if record is not None:
                    provider = str(record.vendor or "")
                    api_base = api_base or str(record.api_base or "")
                    api_key = api_key or str(record.api_key or "")

        cfg = resolve_llm_config(
            provider=provider,
            model=model,
            api_base=api_base,
            api_key=api_key,
            model_type=model_type,
            node_id=ctx.node.id,
            tenant_id=ctx.tenant_id,
        )
        temperature = _float(ctx.get("temperature"), default=0.2)
        max_tokens = int(_float(ctx.get("max_tokens"), default=2048))
        started = time.monotonic()
        answer, usage, finish_reason = await chat_completion(
            cfg,
            [
                {
                    "role": "system",
                    "content": (
                        f"你正在执行技能「{skill_name}」。"
                        "请严格按照下面的技能说明完成用户输入，不要执行技能说明之外的额外操作。\n\n"
                        f"{body}"
                    ),
                },
                {"role": "user", "content": skill_input},
            ],
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
            stream=False,
        )
        if not str(answer or "").strip():
            # 空正文不一定是"模型不会答"：推理型模型会先把 max_tokens 花在思考上，
            # finish_reason=length 就是"被预算截断"的铁证（缺陷 DEF-04：实测 1500
            # tokens 也照样空，改到 2048 才出正文）。
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            truncated = (finish_reason or "") == "length"
            if truncated:
                raise ClassifiedError(
                    ErrorCode.LLM_EMPTY_RESPONSE,
                    f"技能「{skill_name}」的模型输出被 max_tokens 截断（{max_tokens}）："
                    f"正文为空，completion_tokens={completion_tokens}，推理过程先耗尽了预算",
                    suggestion=(
                        "把节点的「最大输出 token」调大（该技能实测需要 ≥2048），"
                        "或缩短技能说明 / 技能输入后重试。"
                    ),
                    detail={
                        "skill_id": skill_id,
                        "finish_reason": finish_reason,
                        "max_tokens": max_tokens,
                        "completion_tokens": completion_tokens,
                    },
                    usage=usage,
                )
            raise ClassifiedError(
                ErrorCode.LLM_EMPTY_RESPONSE,
                f"技能「{skill_name}」执行后模型没有返回内容"
                f"（finish_reason={finish_reason or 'unknown'}）",
                suggestion=(
                    "检查模型配置或缩短 / 调整技能输入后重试；"
                    "若反复为空，换一个指令跟随更好的模型。"
                ),
                detail={
                    "skill_id": skill_id,
                    "finish_reason": finish_reason,
                    "completion_tokens": completion_tokens,
                },
                usage=usage,
            )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        usage_payload = usage.to_dict() if hasattr(usage, "to_dict") else {}
        return NodeExecutionResult(
            outputs={
                "text": answer,
                "structured": {},
                "raw": {"usage": usage_payload, "finish_reason": finish_reason},
                "source": "skill",
                "name": skill_name,
            },
            metadata={
                "inputs": {
                    "source": "skill",
                    "execution_mode": "llm",
                    "skill_id": skill_id,
                    "skill_name": skill_name,
                    "model": cfg.model,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "timeout": timeout,
                    "input_chars": len(skill_input),
                },
                "script_count": script_count,
                "scripts_skipped": script_count > 0,
                "scripts_enabled": scripts_enabled,
                "duration_ms": elapsed_ms,
            },
            usage=usage if isinstance(usage, TokenUsage) else None,
        )


    # ── 旧 REST 工具配置（兼容分支）───────────────────────────────────────

    async def _execute_legacy_http(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        from app.core.workflow_engine.executors.http import (
            _guard_private_host,
            _guard_redirect_hop,
            _to_text,
            merge_url_params,
            normalize_key_values,
            reject_non_ascii_headers,
        )
        from app.core.workflow_engine.redaction import redact_url

        resolved = ctx.resolve_config(
            {
                "url": ctx.get("url") or "",
                "headers": ctx.get("headers") or {},
                "params": ctx.get("params") or {},
                "body": ctx.get("body"),
                "auth": ctx.get("auth") or {},
            }
        )
        method = str(ctx.get("method") or "GET").upper()
        url = str(resolved.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise ClassifiedError(
                ErrorCode.TOOL_INVALID_REQUEST,
                f"工具 {ctx.get('name') or ctx.node.id} 的 URL 非法：{url[:100]}",
                suggestion="工具 URL 需为完整 http(s) 地址，支持变量插值。",
            )
        try:
            timeout = float(ctx.get("timeout") or 30.0)
        except (TypeError, ValueError):
            timeout = 30.0
        timeout = max(1.0, min(timeout, 300.0))
        body_type = str(ctx.get("body_type") or "none")

        headers = normalize_key_values(resolved.get("headers"))
        reject_non_ascii_headers(ctx.node.id, headers)
        params = normalize_key_values(resolved.get("params"))
        request_url, params = merge_url_params(url, params)

        auth = resolved.get("auth") or {}
        auth_type = str(auth.get("type") or "none")
        token = str(auth.get("token") or "").strip()
        if auth_type != "none":
            if not token:
                raise ClassifiedError(
                    ErrorCode.TOOL_AUTH_FAILED,
                    f"工具 {ctx.get('name') or ctx.node.id} 配置了 {auth_type} 鉴权但令牌为空",
                    suggestion="在工具配置中填写 token（支持变量引用），或把鉴权类型设为 none。",
                )
            if auth_type == "bearer":
                headers["Authorization"] = f"Bearer {token}"
            elif auth_type == "api_key_header":
                headers[str(auth.get("header_name") or "X-API-Key")] = token
            elif auth_type == "api_key_query":
                params[str(auth.get("query_name") or "apikey")] = token

        data: Any = None
        content: Optional[bytes] = None
        if method in ("GET", "HEAD") and body_type != "none":
            raise ClassifiedError(
                ErrorCode.TOOL_INVALID_REQUEST,
                f"{method} 请求不支持 Body",
            )
        if body_type == "json":
            data = resolved.get("body")
            headers.setdefault("Content-Type", "application/json")
        elif body_type == "form":
            body = resolved.get("body")
            data = (
                {str(k): _to_text(v) for k, v in body.items()}
                if isinstance(body, dict)
                else _to_text(body)
            )
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif body_type == "raw":
            content = _to_text(resolved.get("body")).encode("utf-8")

        try:
            await _guard_private_host(url)
        except ValueError as exc:
            raise ClassifiedError(
                ErrorCode.TOOL_INVALID_REQUEST,
                str(exc),
                suggestion="确认工具地址是公网可访问的；内网工具需设置环境变量 URL_ALLOW_PRIVATE_HOSTS=true。",
                detail={"url": url[:200]},
            ) from exc
        client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            event_hooks={"request": [_guard_redirect_hop]},
        )
        async with client:
            try:
                resp = await client.request(
                    method,
                    request_url,
                    headers=headers,
                    params=params or None,
                    json=data if body_type == "json" else None,
                    data=data if body_type == "form" else None,
                    content=content,
                )
            except httpx.TimeoutException as exc:
                raise ClassifiedError(
                    ErrorCode.TOOL_TIMEOUT_ERROR,
                    f"工具调用超时（{timeout:g}s）：{url[:120]}",
                    suggestion="增大工具节点 timeout；或给工具节点配置 max_retries 重试瞬时失败。",
                    detail={"url": url[:200]},
                ) from exc
            except httpx.HTTPError as exc:
                raise ClassifiedError(
                    ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                    f"工具调用失败：{exc}",
                    detail={"url": url[:200]},
                ) from exc

        body_text, body_encoding, body_truncated, body_bytes = _decode_response_body(resp)
        # 二进制响应（base64）在报错里没有可读性，用体积占位，别把一段 base64 甩给用户
        preview = (
            body_text[:200]
            if body_encoding == "text"
            else f"<{body_encoding}，{body_bytes} 字节>"
        )
        if resp.status_code in (401, 403) and ctx.get("ignore_errors") is not True:
            raise ClassifiedError(
                ErrorCode.TOOL_AUTH_FAILED,
                f"工具鉴权失败（HTTP {resp.status_code}）：{preview}",
                suggestion="检查鉴权类型、令牌值与 header/query 名称；令牌支持变量引用。",
                detail={"status": resp.status_code},
            )
        if resp.status_code >= 400 and ctx.get("ignore_errors") is not True:
            raise ClassifiedError(
                ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                f"工具接口返回 {resp.status_code}：{preview}",
                suggestion="5xx 可配置 max_retries 重试；或打开 ignore_errors 拿到原始响应。",
                detail={"status": resp.status_code},
            )

        parsed: Any = None
        if body_encoding == "text" and (
            "json" in (resp.headers.get("content-type") or "").lower()
            or body_text[:1] in ("{", "[")
        ):
            try:
                parsed = json.loads(body_text)
            except json.JSONDecodeError:
                parsed = None

        data_out: Any = parsed if parsed is not None else {}
        response_key = str(ctx.get("response_key") or "").strip()
        if response_key:
            data_out = _dig_path(data_out, response_key)
            if data_out is None:
                raise ClassifiedError(
                    ErrorCode.TOOL_RESPONSE_PARSE_ERROR,
                    f"响应中不存在路径 {response_key!r}",
                    suggestion="在调试面板查看工具原始响应（body 字段），确认 response_key 路径正确。",
                    detail={"response_key": response_key, "body_preview": body_text[:300]},
                )

        return NodeExecutionResult(
            outputs={
                "status_code": resp.status_code,
                "data": data_out,
                "body": body_text,
                # 截断与编码必须显式告知调用方（缺陷 Q7）：过去 10MB 就静默截断，
                # 二进制响应还会被 utf-8 replace 成一段乱码却看不出发生了什么。
                "body_encoding": body_encoding,
                "body_bytes": body_bytes,
                "body_truncated": body_truncated,
                "headers": dict(resp.headers.items()),
            },
            metadata={
                "inputs": {
                    "method": method,
                    "url": redact_url(url),
                    "auth_type": auth_type,
                    "body_type": body_type,
                    "response_key": response_key or None,
                },
                "actual_url": redact_url(str(resp.url)),
                "output_truncated": body_truncated,
            },
        )


# ── 新能力调用的参数校验 / 资源读取 ────────────────────────────────────────

#: 超时后仍在后台拆除的任务（stdio 会话等）。留强引用，防止被 GC 提前回收；
#: 完成时自动移除。
_DETACHED: set[asyncio.Future] = set()


async def _await_with_deadline(coro: Any, timeout: float) -> Any:
    """等 `coro` 最多 `timeout` 秒，**到点立刻返回**（不等取消收尾）。

    为什么不用 `asyncio.wait_for`：它超时后会 `await` 被取消的任务真正结束，
    而 MCP stdio 会话拆除要停子进程、关管道，可能再花几秒。实测节点配 3s 时
    实际耗时 6.23s（缺陷 DEF-02），配置值形同虚设。这里超时即抛
    `asyncio.TimeoutError`，取消与拆除交给后台任务收尾。
    """
    task: asyncio.Future = asyncio.ensure_future(coro)
    done, _pending = await asyncio.wait({task}, timeout=timeout)
    if task in done:
        return task.result()

    task.cancel()

    async def _swallow() -> None:
        try:
            await task
        except BaseException:  # noqa: BLE001 - 拆除阶段的异常无处上报
            pass

    detached: asyncio.Future = asyncio.ensure_future(_swallow())
    _DETACHED.add(detached)
    detached.add_done_callback(_DETACHED.discard)
    raise asyncio.TimeoutError


def _mcp_error_text(exc: Any) -> str:
    """从 McpClientError 里取出服务端返回的正文，供错误信息与 detail 使用。"""
    detail = getattr(exc, "detail", None)
    if not isinstance(detail, dict):
        return ""
    blocks = detail.get("content")
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
            continue
        # 非文本块至少说清是什么，别留一句空话
        kind = block.get("type") or "unknown"
        extra = block.get("uri") or block.get("mimeType") or ""
        parts.append(f"[{kind}{(' ' + str(extra)) if extra else ''}]")
    return " | ".join(parts)[:1000]


def _looks_binary(data: bytes) -> bool:
    """粗判二进制：含 NUL 或控制字符占比过高。"""
    if not data:
        return False
    sample = data[:2048]
    if b"\x00" in sample:
        return True
    control = sum(1 for byte in sample if byte < 9 or 13 < byte < 32)
    return control / len(sample) > 0.10


def _decode_response_body(resp: httpx.Response) -> tuple[str, str, bool, int]:
    """把响应体转成 (内容, 编码标记, 是否截断, 原始字节数)。

    文本响应按声明编码解码；二进制响应转 base64 并显式标记，避免
    `errors="replace"` 生成一段既不是原文也不是结构的乱码（缺陷 Q7）。
    """
    raw = resp.content or b""
    total = len(raw)
    truncated = total > _MAX_BODY_BYTES
    chunk = raw[:_MAX_BODY_BYTES]
    content_type = (resp.headers.get("content-type") or "").lower()
    textish = (
        any(key in content_type for key in ("json", "xml", "javascript", "text/", "x-www-form-urlencoded"))
        if content_type
        else not _looks_binary(chunk)
    )
    if textish and not _looks_binary(chunk):
        try:
            return chunk.decode(resp.encoding or "utf-8", errors="replace"), "text", truncated, total
        except LookupError:
            return chunk.decode("utf-8", errors="replace"), "text", truncated, total
    return base64.b64encode(chunk).decode("ascii"), "base64", truncated, total


def _tool_config_error(ctx: NodeExecutionContext, message: str, suggestion: str) -> ClassifiedError:
    return ClassifiedError(
        ErrorCode.TOOL_INVALID_REQUEST,
        f"能力调用节点 {ctx.node.id}：{message}",
        suggestion=suggestion,
    )


def _positive_int(value: Any, name: str, node_id: str) -> int:
    """严格取正整数 ID。

    只接受整数、整数值的浮点与纯数字字符串：过去 `int("23.7")` 直接抛错、但
    `int(23.7)` 会静默截断成 23，一旦拿 ID 做审计归属就对不上（设计不一致项）。
    """
    target = "MCP 服务器" if name == "server_id" else "工具"
    number: Optional[int] = None
    if isinstance(value, bool):
        number = None
    elif isinstance(value, int):
        number = value
    elif isinstance(value, float):
        number = int(value) if value.is_integer() else None
    elif isinstance(value, str):
        text = value.strip()
        if text.lstrip("+-").isdigit():
            number = int(text)
    if number is None:
        raise ClassifiedError(
            ErrorCode.TOOL_INVALID_REQUEST,
            f"能力调用节点 {node_id} 的 {name} 非法：{value!r}（必须是整数，不接受小数）",
            suggestion=f"请在节点中重新选择{target}。",
        )
    if number <= 0:
        raise ClassifiedError(
            ErrorCode.TOOL_INVALID_REQUEST,
            f"能力调用节点 {node_id} 的 {name} 必须是正整数",
            suggestion=f"请在节点中重新选择{target}。",
        )
    return number


def _timeout(value: Any, *, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(1.0, min(number, 600.0))


def _float(value: Any, *, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _schema_type(prop: Any) -> str:
    if not isinstance(prop, dict):
        return ""
    value = prop.get("type")
    if isinstance(value, list):
        return next((str(item) for item in value if item != "null"), "")
    return str(value or "")


def _coerce_arguments(
    values: dict[str, Any], schema: dict[str, Any], node_id: str
) -> dict[str, Any]:
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    result: dict[str, Any] = {}
    for name, prop in properties.items():
        raw = values.get(name)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if name in required:
                raise ClassifiedError(
                    ErrorCode.REQUIRED_PARAM_MISSING,
                    f"能力调用节点 {node_id} 缺少必填参数：{name}",
                    suggestion="在工具参数中填写该字段，或引用上游变量。",
                    detail={"parameter": name},
                )
            continue
        result[name] = _coerce_value(name, raw, prop, node_id)
    # schema 没声明但用户额外填的字段原样保留，方便兼容开放型工具
    for name, raw in values.items():
        if name not in result and name not in properties:
            if raw is not None and not (isinstance(raw, str) and not raw.strip()):
                result[name] = raw
    return result


def _coerce_value(name: str, raw: Any, prop: Any, node_id: str) -> Any:
    kind = _schema_type(prop)
    value: Any
    try:
        if kind in ("integer", "number"):
            if isinstance(raw, bool):
                raise ValueError
            number = float(raw)
            value = int(number) if kind == "integer" else number
        elif kind == "boolean":
            if isinstance(raw, bool):
                value = raw
            else:
                text = str(raw).strip().lower()
                if text in ("true", "1", "yes", "是"):
                    value = True
                elif text in ("false", "0", "no", "否"):
                    value = False
                else:
                    raise ValueError
        elif kind in ("object", "array"):
            value = raw if isinstance(raw, (dict, list)) else json.loads(str(raw))
        elif kind == "string":
            value = str(raw)
        else:
            value = raw
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ClassifiedError(
            ErrorCode.TOOL_INVALID_REQUEST,
            f"能力调用节点 {node_id} 的参数 {name} 不符合 {kind} 类型：{raw!r}",
            suggestion="按工具 inputSchema 填写参数；对象/数组请使用合法 JSON。",
            detail={"parameter": name, "type": kind},
        ) from exc
    _validate_schema_constraints(node_id, name, value, prop, kind)
    return value


def _validate_schema_constraints(
    node_id: str, name: str, value: Any, prop: Any, kind: str
) -> None:
    """按 inputSchema 的 enum / minimum / maximum / minLength / maxLength 前置校验。

    过去只做类型强转与必填（缺陷 DEF-06）：`count=99`（上限 10）、
    `location="Paris"`（enum 三选一）都会被原样发给服务端，服务端报错后又被
    归成 `TOOL_RESPONSE_PARSE_ERROR` —— 明明是"参数填错了"，用户却在查响应解析。
    """
    if not isinstance(prop, dict):
        return
    allowed = prop.get("enum")
    if isinstance(allowed, list) and allowed:
        if value not in allowed and str(value) not in {str(item) for item in allowed}:
            raise ClassifiedError(
                ErrorCode.TOOL_INVALID_REQUEST,
                f"能力调用节点 {node_id} 的参数 {name} 不在允许范围内：{value!r}",
                suggestion="可选值：" + "、".join(str(item) for item in allowed),
                detail={"parameter": name, "enum": allowed, "value": value},
            )
    if kind in ("integer", "number") and isinstance(value, (int, float)):
        minimum = prop.get("minimum")
        maximum = prop.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            raise _range_error(node_id, name, value, f"不能小于 {minimum}", prop, minimum, "minimum")
        if isinstance(maximum, (int, float)) and value > maximum:
            raise _range_error(node_id, name, value, f"不能大于 {maximum}", prop, maximum, "maximum")
    if kind == "string" and isinstance(value, str):
        min_length = prop.get("minLength")
        max_length = prop.get("maxLength")
        if isinstance(min_length, int) and len(value) < min_length:
            raise _range_error(
                node_id, name, value, f"长度不能短于 {min_length}", prop, min_length, "minLength"
            )
        if isinstance(max_length, int) and len(value) > max_length:
            raise _range_error(
                node_id, name, value, f"长度不能超过 {max_length}", prop, max_length, "maxLength"
            )


def _range_error(
    node_id: str,
    name: str,
    value: Any,
    reason: str,
    prop: Any,
    limit: Any,
    key: str,
) -> ClassifiedError:
    return ClassifiedError(
        ErrorCode.TOOL_INVALID_REQUEST,
        f"能力调用节点 {node_id} 的参数 {name} 超出范围：{value!r}（{reason}）",
        suggestion="按工具 inputSchema 的取值约束调整参数后重试。",
        detail={"parameter": name, key: limit, "value": value},
    )


def _load_skill_body(
    tenant_id: Optional[int], name: str, storage_prefix: Optional[str]
) -> str:
    from app.services.skill_pack_service import pack_storage_prefix, strip_frontmatter
    from app.services.storage import get_storage

    prefix = storage_prefix or pack_storage_prefix(tenant_id, name)
    with get_storage().open(f"{prefix}/SKILL.md") as handle:
        raw = handle.read().decode("utf-8", errors="replace")
    return strip_frontmatter(raw).strip()


def _dig_path(data: Any, path: str) -> Any:
    cur = data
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
