"""
工作流运行编排：把 GraphEngine 的事件流落到数据库（wf_workflow_runs /
wf_node_executions），并向上提供 SSE 订阅句柄与单节点沙箱试跑。

关键设计：
- 引擎与持久化运行在后台 asyncio 任务中，SSE 生成器只是订阅者；
  客户端断开会触发 engine.stop()，运行以 stopped 落库，不会丢失执行记录；
- 所有 DB 写入经 asyncio.to_thread 串行执行（单消费者），避免会话竞争；
- SessionLocal 在模块顶部导入，测试环境通过 monkeypatch 替换。
"""
import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.core.workflow_engine import (
    GraphEngine,
    LangGraphEngine,
    WorkflowDSLError,
    WorkflowEvent,
    parse_graph,
)
from app.core.config import settings
from app.core.workflow_engine.dsl import NODE_TYPES as NODE_TYPES_FOR_TEST
from app.core.workflow_engine.errors import ClassifiedError
from app.core.workflow_engine.executors import get_executor
from app.core.workflow_engine.executors.base import NodeExecutionContext
from app.core.workflow_engine.variables import VariablePool
from app.db.session import SessionLocal
from app.models.workflow import WfNodeExecution, WfNodeExecutionLog, WfWorkflowRun

log = logging.getLogger(__name__)

_TERMINAL_EVENTS = {
    "workflow.completed",
    "workflow.failed",
    "workflow.stopped",
}

_HEARTBEAT_SECONDS = 15.0


class ActiveRun:
    """一次运行的事件订阅句柄。"""

    def __init__(self, run_id: int) -> None:
        self.run_id = run_id
        self.queue: asyncio.Queue[WorkflowEvent | None] = asyncio.Queue()
        self.engine: Optional[GraphEngine] = None
        self.finished = asyncio.Event()

    def stop(self) -> None:
        if self.engine is not None:
            self.engine.stop()


# 进行中的运行注册表（进程内）：run_id -> ActiveRun
_ACTIVE_RUNS: dict[int, ActiveRun] = {}


def get_active_run(run_id: int) -> Optional[ActiveRun]:
    return _ACTIVE_RUNS.get(int(run_id))


# ============================================================
# DB 持久化（同步函数，经 to_thread 调用；每个函数自持会话）
# ============================================================
def _db_create_run(
    tenant_id: int, workflow_id: int, user_id: int, source: str, trigger: str,
    inputs: dict[str, Any], node_count: int, workflow_version_id: Optional[int],
) -> int:
    with SessionLocal() as db:  # type: ignore[call-arg]
        run = WfWorkflowRun(
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            workflow_version_id=workflow_version_id,
            source=source,
            trigger=trigger,
            status="running",
            inputs=inputs,
            node_count=node_count,
            created_by=user_id,
        )
        db.add(run)
        db.commit()
        return run.id


def _db_upsert_node_event(event: WorkflowEvent) -> None:
    """节点事件落库：紧凑状态表 wf_node_executions + 诊断明细表 wf_node_execution_logs。"""
    p = event.payload
    run_id = int(p.get("run_id", 0) or 0)
    node_id = str(p.get("node_id") or "")
    if not run_id or not node_id:
        return
    with SessionLocal() as db:  # type: ignore[call-arg]
        row = (
            db.query(WfNodeExecution)
            .filter(WfNodeExecution.run_id == run_id, WfNodeExecution.node_id == node_id)
            .one_or_none()
        )
        status = str(p.get("status") or "")
        if row is None:
            row = WfNodeExecution(
                tenant_id=int(p.get("tenant_id") or 0),
                run_id=run_id,
                node_id=node_id,
                node_type=str(p.get("node_type") or ""),
                title=str(p.get("title") or ""),
                sequence=int(p.get("sequence") or 0),
                status="running" if status != "skipped" else "skipped",
                started_at=datetime.now(),
            )
            db.add(row)
        if status:
            row.status = status
            if status in ("succeeded", "failed", "skipped"):
                row.finished_at = datetime.now()
        if p.get("elapsed_time") is not None:
            row.elapsed_time = float(p["elapsed_time"])
        if "inputs" in p and p["inputs"] is not None:
            row.inputs = p["inputs"]
        if "outputs" in p and p["outputs"] is not None:
            row.outputs = p["outputs"]
        if p.get("error"):
            row.error_message = str(p["error"])
        tokens = p.get("total_tokens")
        if tokens:
            row.total_tokens = int(tokens)
        if isinstance(p.get("execution_metadata"), dict):
            row.execution_metadata = p["execution_metadata"]

        # ---- 诊断明细表（同事务双写）----
        log_row = (
            db.query(WfNodeExecutionLog)
            .filter(WfNodeExecutionLog.run_id == run_id, WfNodeExecutionLog.node_id == node_id)
            .one_or_none()
        )
        if log_row is None:
            log_row = WfNodeExecutionLog(
                tenant_id=int(p.get("tenant_id") or 0),
                run_id=run_id,
                node_id=node_id,
                node_type=str(p.get("node_type") or ""),
                started_at=datetime.now(),
            )
            db.add(log_row)
        log_row.node_name = str(p.get("title") or "")
        log_row.sequence = int(p.get("sequence") or 0)
        if status:
            log_row.status = status
            if status in ("succeeded", "failed", "skipped"):
                log_row.finished_at = datetime.now()
        if "inputs" in p and p["inputs"] is not None:
            log_row.inputs = p["inputs"]
        if "outputs" in p and p["outputs"] is not None:
            log_row.outputs = p["outputs"]
        if p.get("error_code"):
            log_row.error_type = str(p["error_code"])
        if p.get("error"):
            log_row.error_message = str(p["error"])
        if p.get("stack_trace"):
            log_row.stack_trace = str(p["stack_trace"])
        if p.get("error_suggestion"):
            log_row.error_suggestion = str(p["error_suggestion"])
        if isinstance(p.get("error_detail"), dict):
            log_row.error_detail = p["error_detail"]
        if p.get("elapsed_time") is not None:
            log_row.execution_time_ms = int(float(p["elapsed_time"]) * 1000)
        if p.get("retry_count") is not None:
            log_row.retry_count = int(p["retry_count"])
        tokens = p.get("total_tokens")
        if tokens:
            log_row.total_tokens = int(tokens)
        if isinstance(p.get("execution_metadata"), dict):
            log_row.execution_metadata = p["execution_metadata"]
        if isinstance(p.get("step_logs"), list):
            log_row.step_logs = p["step_logs"]
        db.commit()


def _db_finish_run(event: WorkflowEvent) -> None:
    p = event.payload
    run_id = int(p.get("run_id", 0) or 0)
    if not run_id:
        return
    with SessionLocal() as db:  # type: ignore[call-arg]
        run = db.get(WfWorkflowRun, run_id)
        if run is None:
            return
        run.status = str(p.get("status") or "failed")
        run.outputs = p.get("outputs")
        run.elapsed_time = float(p.get("elapsed_time") or 0.0)
        run.total_tokens = int(p.get("total_tokens") or 0)
        run.error_message = p.get("error")
        if p.get("error_node_id"):
            run.error_node_id = str(p["error_node_id"])
        if p.get("error_code"):
            run.error_code = str(p["error_code"])
        run.finished_at = datetime.now()
        db.commit()


# ============================================================
# 运行驱动
# ============================================================
async def _drive_run(
    handle: ActiveRun,
    engine: GraphEngine,
    tenant_id: int,
) -> None:
    persist_queue: asyncio.Queue[Any] = asyncio.Queue()
    # 队列关闭哨兵：消费者收到它就退出（不能用 None 之外的普通值，事件是对象）
    _sentinel = object()

    def on_event(event: WorkflowEvent) -> None:
        # 给持久化事件补 tenant_id（node 事件里没有）
        if event.type.startswith("node."):
            event.payload.setdefault("tenant_id", tenant_id)
        handle.queue.put_nowait(event)
        if event.type != "node.delta":
            persist_queue.put_nowait(event)

    async def _consume_persist_queue() -> None:
        """单消费者：事件一到就落库，而不是等整次运行结束后再一次性排空。

        之前是「run() 返回后在 finally 里 drain」，于是运行期间数据库里看不到任何
        节点记录，进程若中途崩溃则这次运行连一条节点执行明细都不会留下。改成并发
        消费者后，节点状态随执行进度增量落库（顺序仍由单消费者 FIFO 保证，终止事件
        一定排在所有节点事件之后）。
        """
        while True:
            item = await persist_queue.get()
            if item is _sentinel:
                return
            try:
                await _persist_one(item)
            except Exception:  # noqa: BLE001
                # 落库失败不能打断事件流（SSE 与引擎都还在跑），记日志继续
                log.exception("工作流事件落库失败：%s", getattr(item, "type", "?"))

    engine._on_event = on_event
    consumer = asyncio.create_task(_consume_persist_queue())
    try:
        result = await engine.run()
        # 兜底落库最终状态（stop 场景 engine.run 内部也发 stopped 事件）
        if result.status == "stopped":
            persist_queue.put_nowait(
                WorkflowEvent("workflow.stopped", {
                    "run_id": handle.run_id, "status": "stopped",
                    "elapsed_time": result.elapsed_time, "total_tokens": result.total_tokens,
                })
            )
    finally:
        persist_queue.put_nowait(_sentinel)
        try:
            # 等消费者把队列排空再放行 finished：阻塞式 /run 返回时数据必须已经落库
            await consumer
        except BaseException:  # noqa: BLE001  含 CancelledError（进程收尾场景）
            consumer.cancel()
        _ACTIVE_RUNS.pop(handle.run_id, None)
        handle.finished.set()

async def _persist_one(event: WorkflowEvent) -> None:
    await asyncio.to_thread(_dispatch_persist, event)


def _dispatch_persist(event: WorkflowEvent) -> None:
    if event.type == "workflow.started":
        return  # run 行已在启动时创建
    if event.type in ("node.delta", "node.log", "answer"):
        # 高频/流式事件不逐条落库：step_logs 随 node.completed 批量持久化
        return
    if event.type.startswith("node."):
        _db_upsert_node_event(event)
    elif event.type in ("workflow.completed", "workflow.failed", "workflow.stopped"):
        _db_finish_run(event)


async def start_run(
    *,
    graph_dsl: dict[str, Any],
    inputs: dict[str, Any],
    tenant_id: int,
    user_id: int,
    workflow_id: int,
    source: str,
    trigger: str,
    workflow_version_id: Optional[int] = None,
    stream: bool = False,
) -> ActiveRun:
    """创建运行记录并启动后台引擎。抛出 WorkflowDSLError 交给调用方转 400。"""
    graph = parse_graph(graph_dsl)
    run_id = await asyncio.to_thread(
        _db_create_run,
        tenant_id, workflow_id, user_id, source, trigger,
        inputs, len(graph.nodes), workflow_version_id,
    )
    handle = ActiveRun(run_id)
    # 执行引擎：默认 LangGraph（settings.WORKFLOW_ENGINE），native 用于灰度/回退
    engine_cls = LangGraphEngine if settings.WORKFLOW_ENGINE == "langgraph" else GraphEngine
    engine = engine_cls(
        graph,
        inputs,
        run_id=str(run_id),
        tenant_id=tenant_id,
        stream=stream,
    )
    handle.engine = engine
    _ACTIVE_RUNS[run_id] = handle
    asyncio.create_task(_drive_run(handle, engine, tenant_id))
    return handle


# ============================================================
# 单节点沙箱试跑（不落库）
# ============================================================
async def test_node(
    node_type: str,
    data: dict[str, Any],
    inputs: dict[str, Any],
    *,
    stream: bool = False,
) -> dict[str, Any]:
    from app.core.workflow_engine.dsl import GraphSpec, NodeSpec

    try:
        executor = get_executor(node_type)
    except KeyError:
        raise KeyError(f"节点类型 {node_type!r} 不存在，可选：{sorted(NODE_TYPES_FOR_TEST)}")

    node = NodeSpec(
        id="test_node",
        type=node_type,
        title=f"试跑-{node_type}",
        position={"x": 0, "y": 0},
        data=data,
    )
    graph = GraphSpec(nodes={node.id: node}, edges=[], start_id=node.id, end_ids=[])
    pool = pool_from_inputs(inputs)
    deltas: list[str] = []

    ctx = NodeExecutionContext(
        run_id="node-test",
        tenant_id=None,
        node=node,
        graph=graph,
        pool=pool,
        inputs=inputs,
        emit_delta=deltas.append,
        stream_enabled=stream,
    )
    t0 = time.monotonic()
    try:
        result = await asyncio.wait_for(executor.execute(ctx), timeout=180.0)
    except asyncio.TimeoutError:
        raise TimeoutError("节点试跑超时（180 秒）")
    except ClassifiedError as exc:
        from app.core.workflow_engine.errors import capture_stack

        return {
            "status": "failed",
            "outputs": {},
            "metadata": {"error_detail": exc.detail},
            "elapsed_time": round(time.monotonic() - t0, 4),
            "total_tokens": 0,
            "error": exc.message,
            "error_code": exc.code,
            "error_suggestion": exc.suggestion,
            "stack_trace": capture_stack(exc),
        }
    elapsed = time.monotonic() - t0

    usage = result.usage
    return {
        "status": "succeeded",
        "outputs": result.outputs,
        "metadata": {**result.metadata, "deltas": deltas if stream else None},
        "elapsed_time": round(elapsed, 4),
        "total_tokens": usage.total_tokens if usage else 0,
        "error": None,
        "error_code": None,
    }


def pool_from_inputs(inputs: dict[str, Any]) -> VariablePool:
    """根据 inputs 构造变量池：inputs 支持 {'pool': {node_id: outputs}} 或 {'vars': {...}}。"""
    pool = VariablePool()
    nested = inputs.get("pool")
    if isinstance(nested, dict):
        for node_id, outputs in nested.items():
            if isinstance(outputs, dict):
                pool.set_node_outputs(str(node_id), outputs)
    flat = inputs.get("vars")
    if isinstance(flat, dict):
        # 未指定来源节点时挂到 start 节点（前端传 start 输出）
        pool.set_node_outputs(str(inputs.get("source_node_id") or "start"), flat)
    return pool


def serialize_event(event: WorkflowEvent) -> dict[str, Any]:
    """事件转 JSON 安全 dict（用于 SSE data）。"""
    payload = event.payload
    try:
        json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        payload = json.loads(json.dumps(payload, ensure_ascii=False, default=str))
    return {"event": event.type, "data": payload, "ts": event.ts}
