"""
LangGraph 版工作流调度器。

对外接口与 `GraphEngine` 完全一致（同样的构造参数、`run() -> RunResult`、`stop()`），
产生的事件流（node.started / node.delta / node.log / node.completed / workflow.*）与
节点状态（pending/running/succeeded/failed/skipped）逐条等价，因此 runner 的持久化、
SSE、以及前端都无需改动。

与 GraphEngine 的关系：
- GraphEngine 是「自研 asyncio DAG 调度器」，本模块是「LangGraph StateGraph 调度器」；
- 15 个 executor 的业务逻辑（execute / branch_taken）原样复用为 LangGraph 的节点函数；
- 语义差异（本引擎 AND 屏障、SKIPPED 传播、if_else 分支）用 LangGraph 的
  「每节点一个 gate（join）+ skip 节点 + 条件边」模式等价还原，见下方设计注释。
"""

import asyncio
import time
from typing import Annotated, Any, Callable, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.core.workflow_engine.dsl import GraphSpec, NodeSpec
from app.core.workflow_engine.errors import (
    NON_RETRYABLE_CODES,
    absorb_usage,
    classify,
    format_node_failure,
)
from app.core.workflow_engine.events import WorkflowEvent, WorkflowEventType
from app.core.workflow_engine.executors import get_executor
from app.core.workflow_engine.executors.base import NodeExecutionContext
from app.core.workflow_engine.variables import VariablePool
from app.core.workflow_engine.engine import (
    COMPLETED,
    DEFAULT_NODE_TIMEOUT,
    FAILED,
    MAX_NODE_TIMEOUT,
    NODE_TYPE_DEFAULT_TIMEOUT,
    PENDING,
    RUNNING,
    SKIPPED,
    NodeState,
    RunResult,
    _truncate_pool_snapshot,
    engine_wait_timeout,
)


class _NodeFailed(Exception):
    """节点失败且未开 continue_on_error，中止整图（携带节点定位）。"""

    def __init__(self, node_id: str, title: str, info: Any, message: str) -> None:
        super().__init__(message)
        self.node_id = node_id
        self.title = title
        self.info = info
        self.message = message


def _tick_reducer(left: dict, right: dict) -> dict:
    """gate 计数合并：{node_id: 次数} 逐键相加。"""
    out = dict(left)
    for key, value in right.items():
        out[key] = out.get(key, 0) + value
    return out


class _Runtime:
    """一次运行的可变状态盒：LangGraph 的节点函数通过 state["rt"] 共享它。

    所有对执行结果有影响的状态（节点状态、变量池、分支缓存、序号）都装在这里，
    不进 LangGraph 的 state 通道——那些通道只承载 gate 计数（JSON 安全的 int）。
    """

    def __init__(
        self,
        graph: GraphSpec,
        inputs: Optional[dict[str, Any]],
        *,
        run_id: str,
        tenant_id: Optional[int],
        user_id: Optional[int],
        workflow_id: Optional[int],
        stream: bool,
        max_concurrency: int,
        on_event: Optional[Callable[[WorkflowEvent], None]],
        conversation_history: Optional[list[dict[str, Any]]] = None,
        long_memory: Optional[list[str]] = None,
    ) -> None:
        self.graph = graph
        self.inputs = dict(inputs or {})
        self.run_id = str(run_id)
        self.tenant_id = tenant_id
        # 发起这次运行的人（见 NodeExecutionContext.user_id）
        self.user_id = user_id
        # 上传资产 (document / image) 的 tenant + workflow 复核依据
        self.workflow_id = workflow_id
        self.stream = stream
        self.conversation_history = list(conversation_history or [])
        self.long_memory = list(long_memory or [])
        self._on_event = on_event
        self.semaphore = asyncio.Semaphore(max(1, min(max_concurrency, 50)))

        self.pool = VariablePool()
        self.states: dict[str, NodeState] = {
            nid: NodeState(nid, n.type, n.title) for nid, n in graph.nodes.items()
        }
        self.result = RunResult("succeeded")
        self.branch_cache: dict[str, Optional[str]] = {}
        self._sequence = 0
        self._started_at = 0.0
        self.engine_factory: Optional[Callable[..., Any]] = None

    # ---- 与 GraphEngine 对齐的工具 ----
    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event:
            try:
                self._on_event(WorkflowEvent(event_type, payload))
            except Exception:  # noqa: BLE001
                pass

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def active_incoming(self, node_id: str) -> list:
        """与 GraphEngine._active_incoming 等价，但只在「所有来源已终结」时被调用。"""
        active = []
        for edge in self.graph.incoming(node_id):
            src = self.states[edge.source]
            if src.status == SKIPPED:
                continue
            if src.status == FAILED:
                active.append(edge)
                continue
            branch = self.branch_cache.get(edge.source)
            if edge.source_handle is not None and edge.source_handle != branch:
                continue
            active.append(edge)
        return active

    def _init_global_variables(self) -> None:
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

    def _skip_pending(self, reason: str) -> None:
        for s in self.states.values():
            if s.status in (PENDING, RUNNING):
                s.status = SKIPPED
                s.metadata["skip_reason"] = reason
                s.add_log(self, "warn", f"运行终止（{reason}），本节点被跳过")
                self._emit(WorkflowEventType.NODE_COMPLETED, {
                    "run_id": self.run_id, **s.to_payload(include_outputs=False),
                })

    def _finalize(self) -> None:
        self.result.elapsed_time = time.monotonic() - self._started_at
        self.result.total_tokens = sum(s.usage_total for s in self.states.values())
        self.result.node_states = self.states


# ============================================================
# 节点包装（LangGraph 节点函数）
# ============================================================
def _exec_node_factory(runtime: _Runtime, node_id: str):
    """返回 LangGraph 节点函数：执行一个工作流节点并广播下游 gate 计数。"""

    async def run(state: dict) -> dict:
        node: NodeSpec = runtime.graph.node(node_id)
        executor = get_executor(node.type)
        s = runtime.states[node_id]

        s.sequence = runtime._next_sequence()
        s.status = RUNNING
        runtime._emit(WorkflowEventType.NODE_STARTED, {
            "run_id": runtime.run_id,
            "node_id": node_id,
            "node_type": s.node_type,
            "title": s.title,
            "sequence": s.sequence,
        })

        def emit_delta(text: str) -> None:
            runtime._emit(WorkflowEventType.NODE_DELTA, {
                "run_id": runtime.run_id, "node_id": node_id, "delta": text,
            })

        def emit_log(level: str, message: str, data: Optional[dict] = None) -> None:
            s.add_log(runtime, level, message, data)

        def emit_event(event_type: str, payload: dict[str, Any]) -> None:
            runtime._emit(event_type, {"run_id": runtime.run_id, "node_id": node_id, **payload})

        ctx = NodeExecutionContext(
            run_id=runtime.run_id,
            tenant_id=runtime.tenant_id,
            user_id=runtime.user_id,
            workflow_id=runtime.workflow_id,
            node=node,
            graph=runtime.graph,
            pool=runtime.pool,
            inputs=runtime.inputs if node.type == "start" else {},
            conversation_history=runtime.conversation_history,
            long_memory=runtime.long_memory,
            emit_delta=emit_delta,
            stream_enabled=runtime.stream,
            emit_log=emit_log,
            emit_event=emit_event,
            engine_factory=getattr(runtime, "engine_factory", None),
        )

        timeout = _node_timeout(node)
        max_retries = _max_retries(node)
        t0 = time.monotonic()
        last_exc: Optional[BaseException] = None
        result = None

        async with runtime.semaphore:
            s.add_log(runtime, "info", f"开始执行（{node.type}，超时 {timeout:g}s，最多重试 {max_retries} 次）")
            for attempt in range(1, max_retries + 2):
                s.attempt = attempt
                s.retry_count = attempt - 1
                if attempt > 1:
                    s.add_log(runtime, "warn", f"第 {attempt} 次尝试（重试 {attempt - 1}/{max_retries}）")
                    await asyncio.sleep(min(0.5 * (attempt - 1), 2.0))
                try:
                    result = await asyncio.wait_for(
                        executor.execute(ctx), timeout=engine_wait_timeout(node, timeout)
                    )
                    if attempt > 1:
                        s.add_log(runtime, "info", f"第 {attempt} 次尝试成功，总耗时 {time.monotonic() - t0:.3f}s")
                    s.elapsed = time.monotonic() - t0
                    break
                except asyncio.CancelledError:
                    raise
                except BaseException as exc:  # noqa: BLE001
                    s.elapsed = time.monotonic() - t0
                    last_exc = exc
                    # 失败前已发生的 token 用量照样记（缺陷 D5）；重试时累加
                    absorb_usage(s, exc)
                    info = classify(exc, node.type)
                    if info.code in NON_RETRYABLE_CODES or attempt > max_retries:
                        if attempt <= max_retries:
                            s.add_log(runtime, "warn", f"错误 {info.code} 不可重试，立即失败")
                        # 失败（含不可重试）：统一在下面按 continue_on_error 分流
                        result = None
                        break
                    s.add_log(runtime, "warn", f"第 {attempt} 次尝试失败：{info.message}")

        # 成功 / 失败分流（与 GraphEngine._loop 的任务回调等价）
        if last_exc is not None and result is None:
            info = classify(last_exc, node.type)
            s.status = FAILED
            s.apply_error(info)
            s.inputs_snapshot = _truncate_pool_snapshot(runtime.pool)
            s.add_log(runtime, "error", f"执行失败：{info.message}", info.detail)
            runtime._emit(WorkflowEventType.NODE_COMPLETED, {
                "run_id": runtime.run_id, **s.to_payload(),
            })
            if node.data.get("continue_on_error") is not True:
                raise _NodeFailed(
                    node_id,
                    s.title,
                    info,
                    format_node_failure(s.title, info),
                )
            # 容错放行：标记失败节点，让下游引用解析成空值（审计 A1）
            s.outputs = {}
            runtime.pool.set_failed(node_id)
        else:
            s.status = COMPLETED
            s.outputs = result.outputs
            s.metadata = result.metadata
            s.inputs_snapshot = result.metadata.get("inputs", {})
            if result.usage:
                s.usage_prompt = result.usage.prompt_tokens
                s.usage_completion = result.usage.completion_tokens
                s.usage_total = result.usage.total_tokens
            runtime.pool.set_node_outputs(node_id, result.outputs)
            runtime._emit(WorkflowEventType.NODE_COMPLETED, {
                "run_id": runtime.run_id, **s.to_payload(),
            })
            if node.type == "end":
                runtime.result.outputs.update(result.outputs)
            runtime.branch_cache[node_id] = executor.branch_taken(node, result)

        # 向所有后继的 gate 广播一次计数（无论成功/失败/继续），保证汇合能完成
        return {"ticks": {e.target: 1 for e in runtime.graph.outgoing(node_id)}}

    return run


def _skip_node_factory(runtime: _Runtime, node_id: str):
    async def run(state: dict) -> dict:
        s = runtime.states[node_id]
        s.sequence = runtime._next_sequence()
        s.status = SKIPPED
        s.metadata["skip_reason"] = s.metadata.get("skip_reason") or "no_active_upstream"
        runtime._emit(WorkflowEventType.NODE_COMPLETED, {
            "run_id": runtime.run_id, **s.to_payload(include_outputs=False),
        })
        return {"ticks": {e.target: 1 for e in runtime.graph.outgoing(node_id)}}

    return run


def _gate_router(runtime: _Runtime, node_id: str, incoming_count: int):
    def router(state: dict) -> str:
        if state["ticks"].get(node_id, 0) < incoming_count:
            return "wait"
        if runtime.active_incoming(node_id):
            return "run"
        return "skip"

    return router


def _node_timeout(node: NodeSpec) -> float:
    default = NODE_TYPE_DEFAULT_TIMEOUT.get(node.type, DEFAULT_NODE_TIMEOUT)
    field = "parse_timeout" if node.type == "document_extractor" else "timeout"
    try:
        t = float(node.data.get(field))
    except (TypeError, ValueError):
        return default
    return max(1.0, min(t, MAX_NODE_TIMEOUT))


def _max_retries(node: NodeSpec) -> int:
    try:
        r = int(node.data.get("max_retries"))
    except (TypeError, ValueError):
        return 0
    return max(0, min(r, 5))


# ============================================================
# 编译
# ============================================================
def _compile(runtime: _Runtime) -> Any:
    graph = runtime.graph
    schema = {
        "rt": Any,
        "ticks": Annotated[dict, _tick_reducer],
    }
    state_type = TypedDict("_WFState", schema)  # type: ignore[call-arg]

    builder = StateGraph(state_type)
    builder.add_node(f"exec__{graph.start_id}", _exec_node_factory(runtime, graph.start_id))
    builder.add_edge(START, f"exec__{graph.start_id}")

    for nid, node in graph.nodes.items():
        if node.type == "start":
            continue
        incoming = graph.incoming(nid)
        builder.add_node(f"gate__{nid}", _gate_node_factory(runtime))
        builder.add_node(f"exec__{nid}", _exec_node_factory(runtime, nid))
        builder.add_node(f"skip__{nid}", _skip_node_factory(runtime, nid))
        builder.add_conditional_edges(
            f"gate__{nid}",
            # gate 等的是「每个来源节点各广播一次」（来源的 exec 与 skip 只会运行其一，
            # 广播的 ticks 字典又按目标去重）——所以计数要按**去重后的来源数**，
            # 不能按边数。同一来源的多条分支边（如两条 case 线汇入同一节点）
            # 只会贡献 1 个 tick，按边数等就会永远等不齐，节点既不执行也不跳过
            _gate_router(runtime, nid, len({e.source for e in incoming})),
            {"run": f"exec__{nid}", "skip": f"skip__{nid}", "wait": END},
        )

    # 边：每个节点（exec 与 skip）→ 每个后继的 gate；end 与零入度节点到 END / 立即 skip
    for node in graph.nodes.values():
        successors = graph.outgoing(node.id)
        if node.type == "end":
            builder.add_edge(f"exec__{node.id}", END)
            builder.add_edge(f"skip__{node.id}", END)
            continue
        for e in successors:
            builder.add_edge(f"exec__{node.id}", f"gate__{e.target}")
            if node.type != "start":
                builder.add_edge(f"skip__{node.id}", f"gate__{e.target}")
        # 非 start 且没有入边：无法收到任何 gate 计数 → 立即按 skip 处理
        if node.type != "start" and not graph.incoming(node.id):
            builder.add_edge(START, f"skip__{node.id}")

    return builder.compile()


def _gate_node_factory(runtime: _Runtime):
    async def run(state: dict) -> dict:
        return {"ticks": {}}

    return run


class LangGraphEngine:
    """LangGraph 版的一次性工作流调度器（对外与 GraphEngine 同构）。"""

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
        self.rt = _Runtime(
            graph,
            inputs,
            run_id=run_id,
            tenant_id=tenant_id,
            user_id=user_id,
            workflow_id=workflow_id,
            stream=stream,
            max_concurrency=max_concurrency,
            on_event=on_event,
            conversation_history=conversation_history,
            long_memory=long_memory,
        )
        # 迭代节点的子图也走 LangGraph（构造签名一致，直接注入本类即可）
        self.rt.engine_factory = LangGraphEngine
        self._compiled = _compile(self.rt)
        self._task: Optional[asyncio.Task] = None

    # 与 GraphEngine 保持同一契约：事件回调挂在「引擎」上（runner 会 engine._on_event = fn）。
    # 本类内部实际发事件的是 _Runtime._emit，所以这里把属性读写透传到 runtime。
    @property
    def _on_event(self) -> Optional[Callable[[WorkflowEvent], None]]:
        return self.rt._on_event

    @_on_event.setter
    def _on_event(self, fn: Optional[Callable[[WorkflowEvent], None]]) -> None:
        self.rt._on_event = fn

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()

    async def run(self) -> RunResult:
        rt = self.rt
        rt._started_at = time.monotonic()
        rt._init_global_variables()
        rt._emit(WorkflowEventType.WORKFLOW_STARTED, {
            "run_id": rt.run_id,
            "inputs": rt.inputs,
            "node_count": len(rt.graph.nodes),
        })

        async def _drive() -> dict:
            return await self._compiled.ainvoke({"rt": rt, "ticks": {}})

        self._task = asyncio.create_task(_drive())
        try:
            await self._task
        except asyncio.CancelledError:
            rt.result.status = "stopped"
            rt._skip_pending("stopped")
            rt._finalize()
            rt._emit(WorkflowEventType.WORKFLOW_STOPPED, {
                "run_id": rt.run_id, **rt.result.to_payload(),
            })
            return rt.result
        except _NodeFailed as exc:
            rt.result.status = "failed"
            rt.result.error = exc.message
            rt.result.error_node_id = exc.node_id
            rt.result.error_code = exc.info.code
            rt._skip_pending("run_failed")
            rt._finalize()
            # 与 GraphEngine 同口径：失败事件也带 elapsed_time / total_tokens，
            # 否则运行历史里失败记录的耗时与 Token 永远是 0。
            rt._emit(WorkflowEventType.WORKFLOW_FAILED, {
                "run_id": rt.run_id, **rt.result.to_payload(),
            })
            return rt.result
        else:
            rt._finalize()
            rt._emit(WorkflowEventType.WORKFLOW_COMPLETED, {
                "run_id": rt.run_id, **rt.result.to_payload(),
            })
        return rt.result
