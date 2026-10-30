"""
GraphEngine：asyncio 有向无环图调度器。

调度语义（与 Dify 对齐的简化实现）：
- 从 start 节点出发；节点在其所有入边来源终结后判定：
  * 存在激活入边（来源 COMPLETED / FAILED-continue_on_error，且 if_else 分支匹配）
    → 就绪，提交执行（受并发信号量约束）；
  * 激活入边为空（来源被跳过 / 分支未命中 / 无入边）→ SKIPPED，并向下游传播；
- if_else 通过 executor.branch_taken() 决定激活的出边；
- 节点失败且未开启 continue_on_error → 取消在跑任务，未启动节点记为 SKIPPED，整图 FAILED；
- 单节点超时由 asyncio.wait_for 强制（默认 120s，节点 data.timeout 可覆盖，上限 600s）。
"""
import asyncio
import time
from typing import Any, Callable, Optional

from app.core.workflow_engine.dsl import EdgeSpec, GraphSpec, NodeSpec
from app.core.workflow_engine.errors import (
    LLM_BACKED_NODE_TYPES,
    ErrorInfo,
    NON_RETRYABLE_CODES,
    absorb_usage,
    classify,
    format_node_failure,
)
from app.core.workflow_engine.events import WorkflowEvent, WorkflowEventType
from app.core.workflow_engine.executors import get_executor
from app.core.workflow_engine.executors.base import NodeExecutionContext
from app.core.workflow_engine.variables import VariablePool

# 节点状态
PENDING = "pending"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
SKIPPED = "skipped"

TERMINAL_STATES = {COMPLETED, FAILED, SKIPPED}

DEFAULT_NODE_TIMEOUT = 120.0
MAX_NODE_TIMEOUT = 600.0
#: 个别节点类型的默认超时与全局不同。参数提取节点典型用途是「完整复述原文」
#: 这类长值输出，真机实测 6 个长字段要 130～180s（qwen3.8-max，同参数两次跑
#: 差异很大），120s 完全不够；而它的其它约束（字段数、输出上限）都在节点配置里，
#: 放宽超时不会拖累别的节点。
#: 文档提取的整节点执行上限由 parse_timeout 控制（与下载超时分开），
#: docling 冷启动解析实测可超过 100s，默认给 300s。
NODE_TYPE_DEFAULT_TIMEOUT: dict[str, float] = {
    "parameter_extractor": 300.0,
    "document_extractor": 300.0,
}

#: 外层 wait_for 相对节点 timeout 留出的缓冲（秒），只对「内部自己发模型请求」的
#: 节点类型生效。为什么必须有：LLM 节点用**同一个** data.timeout 建 httpx 超时，
#: 两个截止时间相等时外层 asyncio.wait_for 必然先触发，于是线上看到的永远是
#: NODE_TIMEOUT「节点执行超时（llm）」——执行器里那段带模型名、超时秒数、
#: 「调大 max_tokens / 缩短字段」建议的 LLM_TIMEOUT 永远不会被抛出来。
#: 留 3s 让内层先失败（真机测试 W7：timeout=1s 连跑 3 次稳定复现）。
TIMEOUT_GRACE_SECONDS = 3.0

#: 需要外层留缓冲的节点类型：除「内部自己发模型请求」的 LLM 类节点外，
#: 还有能力调用（tool_call）——它的技能 llm / agent 分支内部同样用等长的
#: 超时调模型，而且自带 TOOL_TIMEOUT_ERROR / LLM_TIMEOUT 这类带秒数、带建议的
#: 诊断（缺陷 DEF-02：不给缓冲时外层恒先触发，用户只看得到 NODE_TIMEOUT）。
GRACE_NODE_TYPES = LLM_BACKED_NODE_TYPES | {"tool_call"}


def engine_wait_timeout(node: NodeSpec, timeout: float) -> float:
    """外层硬截止时间。

    对需要缓冲的节点放宽 `TIMEOUT_GRACE_SECONDS`，把「超时归因」交还给执行器
    （TOOL_TIMEOUT_ERROR / LLM_TIMEOUT 比 NODE_TIMEOUT 更有诊断价值）；
    其余节点维持原样，外层 wait_for 仍是它们唯一的超时执行者。
    """
    if node.type in GRACE_NODE_TYPES:
        return timeout + TIMEOUT_GRACE_SECONDS
    return timeout


class NodeState:
    """单个节点的运行态。"""

    MAX_LOGS = 200

    def __init__(self, node_id: str, node_type: str, title: str) -> None:
        self.node_id = node_id
        self.node_type = node_type
        self.title = title
        self.status = PENDING
        self.sequence = 0
        self.error: Optional[str] = None
        self.outputs: dict[str, Any] = {}
        self.metadata: dict[str, Any] = {}
        self.inputs_snapshot: dict[str, Any] = {}
        self.usage_total = 0
        self.usage_prompt = 0
        self.usage_completion = 0
        self.elapsed = 0.0
        # ---- 可观测性 ----
        self.attempt = 0            # 当前尝试次数（1 起）
        self.retry_count = 0        # 已重试次数 = attempt - 1
        self.error_code: Optional[str] = None
        self.error_suggestion: str = ""
        self.error_detail: dict[str, Any] = {}
        self.stack_trace: str = ""
        self.step_logs: list[dict[str, Any]] = []   # 打点日志（毫秒时间戳）

    def add_log(self, engine: "GraphEngine", level: str, message: str, data: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        import time as _time

        entry = {
            "ts": round(_time.time(), 3),
            "level": level,
            "message": message,
            "data": data or {},
        }
        if len(self.step_logs) < self.MAX_LOGS:
            self.step_logs.append(entry)
        engine._emit(WorkflowEventType.NODE_LOG, {
            "run_id": engine.run_id,
            "node_id": self.node_id,
            "node_title": self.title,
            **entry,
        })
        return entry

    def apply_error(self, info: ErrorInfo) -> None:
        self.error = info.message
        self.error_code = info.code
        self.error_suggestion = info.suggestion
        self.error_detail = info.detail
        self.stack_trace = info.stack_trace

    def to_payload(self, include_outputs: bool = True) -> dict[str, Any]:
        # 对外契约（事件/持久层）用 succeeded；引擎内部态为 completed
        public_status = "succeeded" if self.status == COMPLETED else self.status
        payload: dict[str, Any] = {
            "node_id": self.node_id,
            "node_type": self.node_type,
            "title": self.title,
            "status": public_status,
            "sequence": self.sequence,
            "elapsed_time": round(self.elapsed, 4),
            "error": self.error,
            "total_tokens": self.usage_total,
            # 输入/输出拆分：持久层据此写 prompt_tokens / completion_tokens 两列。
            # 此前只抛 total，而这两列在库表里是存在的 —— 结果是 0，成本分析
            # 永远拿不到输入输出占比（真机测试 W1B 实测确认）
            "prompt_tokens": self.usage_prompt,
            "completion_tokens": self.usage_completion,
            "attempt": self.attempt,
            "retry_count": self.retry_count,
            "error_code": self.error_code,
            "error_suggestion": self.error_suggestion,
            "error_detail": self.error_detail,
            "stack_trace": self.stack_trace,
            "step_logs": self.step_logs,
        }
        if include_outputs:
            payload["outputs"] = self.outputs
            payload["inputs"] = self.inputs_snapshot
            payload["execution_metadata"] = self.metadata
        return payload


class RunResult:
    def __init__(self, status: str) -> None:
        self.status = status  # succeeded / failed / stopped
        self.outputs: dict[str, Any] = {}
        self.elapsed_time = 0.0
        self.total_tokens = 0
        self.error: Optional[str] = None
        self.error_node_id: Optional[str] = None
        self.error_code: Optional[str] = None
        self.node_states: dict[str, NodeState] = {}

    def to_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "outputs": self.outputs,
            "elapsed_time": round(self.elapsed_time, 4),
            "total_tokens": self.total_tokens,
            "error": self.error,
            "error_node_id": self.error_node_id,
            "error_code": self.error_code,
        }


class GraphEngine:
    """一次工作流运行的调度器实例（不可复用，跑完即弃）。"""

    def __init__(
        self,
        graph: GraphSpec,
        inputs: Optional[dict[str, Any]] = None,
        *,
        run_id: str = "debug",
        tenant_id: Optional[int] = None,
        user_id: Optional[int] = None,
        workflow_id: Optional[int] = None,
        on_event: Optional[Callable[[WorkflowEvent], None]] = None,
        max_concurrency: int = 10,
        stream: bool = False,
        conversation_history: Optional[list[dict[str, Any]]] = None,
        long_memory: Optional[list[str]] = None,
    ) -> None:
        self.graph = graph
        self.inputs = dict(inputs or {})
        self.run_id = str(run_id)
        self.tenant_id = tenant_id
        # 发起这次运行的人：节点做「按调用方」的数据权限过滤时要用（见 NodeExecutionContext）
        self.user_id = user_id
        # 工作流 id：上传资产（文档 / 图片）按 tenant + workflow 复核时需要
        self.workflow_id = workflow_id
        self.max_concurrency = max(1, min(max_concurrency, 50))
        self.stream = stream
        #: 仅传递给节点上下文；引擎本身不查库、不改变非 LLM 节点行为。
        self.conversation_history = list(conversation_history or [])
        self.long_memory = list(long_memory or [])
        self._on_event = on_event

        self.pool = VariablePool()
        self.states: dict[str, NodeState] = {
            nid: NodeState(nid, n.type, n.title) for nid, n in graph.nodes.items()
        }
        self.result = RunResult("succeeded")
        self._tasks: dict[asyncio.Task, str] = {}
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._sequence = 0
        self._abort_reason: Optional[str] = None
        self._stop_requested = False
        self._started_at = 0.0
        self._branch_cache: dict[str, Optional[str]] = {}

    # ---------- 公共入口 ----------
    async def run(self) -> RunResult:
        self._started_at = time.monotonic()
        self._init_global_variables()
        self._emit(WorkflowEventType.WORKFLOW_STARTED, {
            "run_id": self.run_id,
            "inputs": self.inputs,
            "node_count": len(self.graph.nodes),
        })
        try:
            await self._loop()
        except asyncio.CancelledError:
            self._abort_reason = "stopped"
            await self._cancel_running()
            self._finalize()
            self._emit_terminal("stopped")
            return self.result
        self._finalize()
        if self._abort_reason == "node_failed":
            self.result.status = "failed"
            # 带上完整的 result 载荷：workflow.completed 走的是 to_payload()，
            # 失败事件原先只发 error/error_node_id/error_code，于是 runner 落库时
            # 取不到 elapsed_time / total_tokens，失败记录在运行历史里永远显示
            # 耗时 0、Token 0 —— 恰恰是最需要这两个数字来定位问题的场景。
            self._emit(WorkflowEventType.WORKFLOW_FAILED, {
                "run_id": self.run_id,
                **self.result.to_payload(),
            })
        elif self._abort_reason == "stopped":
            self.result.status = "stopped"
            self._emit(WorkflowEventType.WORKFLOW_STOPPED, {
                "run_id": self.run_id,
                **self.result.to_payload(),
            })
        else:
            self._emit(WorkflowEventType.WORKFLOW_COMPLETED, {"run_id": self.run_id, **self.result.to_payload()})
        return self.result

    def stop(self) -> None:
        """请求停止（客户端断开/用户终止）。"""
        self._stop_requested = True
        for task in list(self._tasks):
            task.cancel()

    # ---------- 调度主循环 ----------
    async def _loop(self) -> None:
        while True:
            if self._abort_reason or self._stop_requested:
                if self._stop_requested and not self._abort_reason:
                    self._abort_reason = "stopped"
                await self._cancel_running()
                self._skip_pending(reason=self._abort_reason or "stopped")
                return

            launched = self._launch_ready()
            pending_left = [nid for nid, s in self.states.items() if s.status == PENDING]

            if not pending_left and not self._tasks:
                return  # 全部终结
            if not self._tasks:
                if launched:
                    continue  # 理论不可达，防御
                raise RuntimeError(
                    "调度器死锁：存在永远无法就绪的节点 "
                    f"{pending_left}（请检查图结构）"
                )

            done, _ = await asyncio.wait(set(self._tasks), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                node_id = self._tasks.pop(task)
                state = self.states[node_id]
                try:
                    result = task.result()
                except asyncio.CancelledError:
                    state.status = SKIPPED
                    state.metadata["skip_reason"] = "cancelled"
                    continue
                except BaseException as exc:  # noqa: BLE001
                    state.status = FAILED
                    info = classify(exc, state.node_type)
                    state.apply_error(info)
                    # 失败时快照变量池（截断），回答"因何种入参失败"
                    state.inputs_snapshot = _truncate_pool_snapshot(self.pool)
                    state.add_log(self, "error", f"执行失败：{info.message}", info.detail)
                    self._emit(WorkflowEventType.NODE_COMPLETED, {
                        "run_id": self.run_id,
                        **state.to_payload(),
                    })
                    if self.graph.node(node_id).data.get("continue_on_error") is not True:
                        self._abort_reason = "node_failed"
                        self.result.error = format_node_failure(state.title, info)
                        self.result.error_node_id = node_id
                        self.result.error_code = info.code
                        await self._cancel_running()
                        self._skip_pending(reason="run_failed")
                        return
                    # 容错放行：把失败节点标记为「输出为空」，让下游引用解析成空值
                    # （而不是「变量不存在」→ VARIABLE_NOT_FOUND），容错才真正成立（审计 A1）
                    state.outputs = {}
                    self.pool.set_failed(node_id)
                    continue

                # 成功路径
                state.status = COMPLETED
                state.outputs = result.outputs
                state.metadata = result.metadata
                state.inputs_snapshot = result.metadata.get("inputs", {})
                if result.usage:
                    state.usage_prompt = result.usage.prompt_tokens
                    state.usage_completion = result.usage.completion_tokens
                    state.usage_total = result.usage.total_tokens
                self.pool.set_node_outputs(node_id, result.outputs)
                self._emit(WorkflowEventType.NODE_COMPLETED, {
                    "run_id": self.run_id,
                    **state.to_payload(),
                })

                if self.graph.node(node_id).type == "end":
                    self.result.outputs.update(result.outputs)

                branch = get_executor(self.graph.node(node_id).type).branch_taken(
                    self.graph.node(node_id), result
                )
                self._branch_cache[node_id] = branch

    # ---------- 就绪判定与启动 ----------
    def _launch_ready(self) -> int:
        launched = 0
        for node_id, state in self.states.items():
            if state.status != PENDING:
                continue
            node = self.graph.node(node_id)
            if node.type == "start":
                pass  # start 无入边，直接就绪
            else:
                active = self._active_incoming(node_id)
                if not active:
                    state.status = SKIPPED
                    state.metadata["skip_reason"] = "no_active_upstream"
                    self._emit(WorkflowEventType.NODE_COMPLETED, {
                        "run_id": self.run_id,
                        **state.to_payload(include_outputs=False),
                    })
                    continue
                # 仅等待仍在运行/排队中的来源；FAILED 来源必然开启了 continue_on_error
                # （否则中止已在任务回调里触发），可直接放行。
                if any(self.states[e.source].status in (PENDING, RUNNING) for e in active):
                    continue  # 上游未终结，等待
            self._start_task(node_id)
            launched += 1
        return launched

    def _active_incoming(self, node_id: str) -> list[EdgeSpec]:
        """未被跳过传播淘汰的入边。"""
        active = []
        for edge in self.graph.incoming(node_id):
            src_state = self.states[edge.source]
            if src_state.status == SKIPPED:
                continue
            if src_state.status == PENDING or src_state.status == RUNNING:
                active.append(edge)  # 上游仍在跑，先计入等待名单
                continue
            if src_state.status == FAILED:
                active.append(edge)
                continue
            branch = self._branch_cache.get(edge.source)
            if edge.source_handle is not None and edge.source_handle != branch:
                continue  # 分支未命中
            active.append(edge)
        return active

    def _start_task(self, node_id: str) -> None:
        state = self.states[node_id]
        self._sequence += 1
        state.sequence = self._sequence
        state.status = RUNNING
        self._emit(WorkflowEventType.NODE_STARTED, {
            "run_id": self.run_id,
            "node_id": node_id,
            "node_type": state.node_type,
            "title": state.title,
            "sequence": state.sequence,
        })
        task = asyncio.create_task(self._run_node(node_id))
        self._tasks[task] = node_id

    async def _run_node(self, node_id: str) -> Any:
        node = self.graph.node(node_id)
        executor = get_executor(node.type)
        state = self.states[node_id]
        t0 = time.monotonic()

        def emit_delta(text: str) -> None:
            self._emit(WorkflowEventType.NODE_DELTA, {
                "run_id": self.run_id,
                "node_id": node_id,
                "delta": text,
            })

        def emit_log(level: str, message: str, data: Optional[dict] = None) -> None:
            state.add_log(self, level, message, data)

        def emit_event(event_type: str, payload: dict[str, Any]) -> None:
            self._emit(event_type, {"run_id": self.run_id, "node_id": node_id, **payload})

        ctx = NodeExecutionContext(
            run_id=self.run_id,
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            workflow_id=self.workflow_id,
            node=node,
            graph=self.graph,
            pool=self.pool,
            inputs=self.inputs if node.type == "start" else {},
            conversation_history=self.conversation_history,
            long_memory=self.long_memory,
            emit_delta=emit_delta,
            stream_enabled=self.stream,
            emit_log=emit_log,
            emit_event=emit_event,
        )
        timeout = self._node_timeout(node)
        max_retries = self._max_retries(node)

        async with self._semaphore:
            state.add_log(self, "info", f"开始执行（{node.type}，超时 {timeout:g}s，最多重试 {max_retries} 次）")
            last_exc: Optional[BaseException] = None
            for attempt in range(1, max_retries + 2):
                state.attempt = attempt
                state.retry_count = attempt - 1
                if attempt > 1:
                    state.add_log(self, "warn", f"第 {attempt} 次尝试（重试 {attempt - 1}/{max_retries}）")
                    await asyncio.sleep(min(0.5 * (attempt - 1), 2.0))
                try:
                    result = await asyncio.wait_for(
                        executor.execute(ctx), timeout=engine_wait_timeout(node, timeout)
                    )
                    if attempt > 1:
                        state.add_log(self, "info", f"第 {attempt} 次尝试成功，总耗时 {time.monotonic() - t0:.3f}s")
                    state.elapsed = time.monotonic() - t0
                    return result
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001
                    state.elapsed = time.monotonic() - t0
                    last_exc = exc
                    # 失败前已经发生的 token 用量照样计入（缺陷 D5）；重试时累加
                    absorb_usage(state, exc)
                    info = classify(exc, node.type)
                    # 配置类错误（变量缺失/参数非法/语法错误）重试无意义，立即失败；
                    # 名单单一来源（errors.NON_RETRYABLE_CODES），native 与 langgraph 共用
                    if info.code in NON_RETRYABLE_CODES or attempt > max_retries:
                        if attempt <= max_retries:
                            state.add_log(self, "warn", f"错误 {info.code} 不可重试，立即失败")
                        raise
                    state.add_log(self, "warn", f"第 {attempt} 次尝试失败 [{info.code}]：{info.message}")
        raise last_exc if last_exc else RuntimeError("节点执行异常退出")  # pragma: no cover

    @staticmethod
    def _max_retries(node) -> int:
        try:
            r = int(node.data.get("max_retries"))
        except (TypeError, ValueError):
            return 0
        return max(0, min(r, 5))

    @staticmethod
    def _node_timeout(node) -> float:
        default = NODE_TYPE_DEFAULT_TIMEOUT.get(node.type, DEFAULT_NODE_TIMEOUT)
        field = "parse_timeout" if node.type == "document_extractor" else "timeout"
        try:
            t = float(node.data.get(field))
        except (TypeError, ValueError):
            return default
        return max(1.0, min(t, MAX_NODE_TIMEOUT))

    # ---------- 收尾 ----------
    async def _cancel_running(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for task, node_id in self._tasks.items():
            state = self.states[node_id]
            if state.status in (RUNNING, PENDING):
                state.status = SKIPPED
                state.metadata["skip_reason"] = "run_aborted"
                state.add_log(self, "warn", "运行被中止，本节点未继续执行", {"task_cancelled": task.cancelled()})
                self._emit(WorkflowEventType.NODE_COMPLETED, {
                    "run_id": self.run_id,
                    **state.to_payload(include_outputs=False),
                })
        self._tasks.clear()

    def _skip_pending(self, reason: str) -> None:
        for state in self.states.values():
            if state.status == PENDING:
                state.status = SKIPPED
                state.metadata["skip_reason"] = reason
                state.add_log(self, "warn", f"运行终止（{reason}），本节点被跳过")
                self._emit(WorkflowEventType.NODE_COMPLETED, {
                    "run_id": self.run_id,
                    **state.to_payload(include_outputs=False),
                })

    def _finalize(self) -> None:
        self.result.elapsed_time = time.monotonic() - self._started_at
        self.result.total_tokens = sum(s.usage_total for s in self.states.values())
        self.result.node_states = self.states

    def _emit_terminal(self, status: str) -> None:
        # 同样带上 result 载荷（耗时/Token），与另两条终止路径保持一致
        self._emit(WorkflowEventType.WORKFLOW_STOPPED, {
            "run_id": self.run_id,
            "status": status,
            **self.result.to_payload(),
        })

    def _init_global_variables(self) -> None:
        """初始化 features.global_variables 声明的全局变量（变量赋值器的目标命名空间）。"""
        declared = (self.graph.features or {}).get("global_variables")
        if not isinstance(declared, list) or not declared:
            return
        values = {
            str(v["name"]): v.get("value")
            for v in declared
            if isinstance(v, dict) and v.get("name")
        }
        if values:
            self.pool.set_node_outputs("_global", values)

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event:
            try:
                self._on_event(WorkflowEvent(event_type, payload))
            except Exception:  # noqa: BLE001  事件回调异常不能影响执行
                pass


def _truncate_pool_snapshot(pool: VariablePool, per_node_limit: int = 2000, max_nodes: int = 20) -> dict[str, Any]:
    """失败诊断用：截断的变量池快照（每个节点的输出最多保留 per_node_limit 字符）。

    超长时保留序列化后的**前 N 个字符原文**（而不是试图再解析回 JSON：截断点可能
    落在半个 token 上，任何"补一下再 loads"的写法都会失败，早先那版给 `}` / `]`
    结尾的串补 `null` 就是这种无效拼接，最终永远走兜底分支）。诊断要的是"当时
    大概是什么"，文本形态已经够用。
    """
    import json as _json

    snapshot: dict[str, Any] = {}
    for node_id, outputs in list(pool.raw().items())[:max_nodes]:
        try:
            text = _json.dumps(outputs, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            snapshot[node_id] = {"_unserializable": str(outputs)[:per_node_limit]}
            continue
        snapshot[node_id] = (
            {"_truncated": text[:per_node_limit]} if len(text) > per_node_limit else outputs
        )
    return snapshot
