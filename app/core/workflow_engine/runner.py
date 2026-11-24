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
from typing import Any, Callable, Optional

from sqlalchemy import func, select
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
from app.core.workflow_engine.errors import ClassifiedError, classify
from app.core.workflow_engine.executors import get_executor
from app.core.workflow_engine.executors.base import NodeExecutionContext
from app.core.workflow_engine.redaction import redact_obj, redact_secrets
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


class WorkflowRunLimitError(RuntimeError):
    """并发运行数已达上限（由 API 层转成 429，审计 #11）。"""


class AppDailyRunLimitError(RuntimeError):
    """应用当日运行次数已达上限（由应用层转成 429）。

    这里的消息只给日志看；面向用户的 429 文案由应用层统一拼装，不在引擎层重复。
    `limit` 供应用层拼文案用。
    """

    def __init__(self, limit: int) -> None:
        super().__init__(f"应用今日运行次数已达上限（{limit}）")
        self.limit = int(limit)


class ActiveRun:
    """一次运行的事件订阅句柄。

    `queue` 是进程内的订阅（编辑器试运行、进程内执行都用它）；
    `sink` 是可选的外部出口：排队执行时由 worker 注入一个「写 Redis 运行日志」
    的回调，这样 API 进程和 worker 之间不需要共享内存。
    """

    def __init__(self, run_id: int, sink: Optional[Callable[[WorkflowEvent], None]] = None) -> None:
        self.run_id = run_id
        self.queue: asyncio.Queue[WorkflowEvent | None] = asyncio.Queue()
        self.engine: Optional[GraphEngine] = None
        self.finished = asyncio.Event()
        self.sink = sink

    def emit(self, event: WorkflowEvent) -> None:
        """事件统一从这里出去。

        有外部出口（worker 写 Redis）时**不再**往本地队列放 —— 本地队列没有
        消费者，流式运行会把每个 delta 都堆在内存里。进程内执行（sink 为空）
        仍然走原来的 asyncio 队列，行为不变。
        """
        if self.sink is None:
            self.queue.put_nowait(event)
            return
        try:
            self.sink(event)
        except Exception:  # noqa: BLE001 - 外部出口异常不能影响运行
            log.exception("运行事件外发失败：run_id=%s", self.run_id)

    def stop(self) -> None:
        if self.engine is not None:
            self.engine.stop()


# 进行中的运行注册表（进程内）：run_id -> ActiveRun
_ACTIVE_RUNS: dict[int, ActiveRun] = {}

#: 并发上限的 check-then-act 收口锁（审计 D2）：并发请求可能同时穿过
#: `len(_ACTIVE_RUNS) >= limit` 的检查，短暂超限。用它把「检查 → 建 run 行 →
#: 登记进 _ACTIVE_RUNS」串成临界区，保证上限真正生效（单进程内）。
_START_LOCK: asyncio.Lock = asyncio.Lock()

#: 运行任务的强引用。asyncio 的文档明确要求保存 create_task 的返回值 ——
#: 只把任务丢给事件循环、自己不持引用，任务可能在执行到一半被 GC 掉；
#: 顺带也能挂完成回调，把「引擎异常」这类静默失败记进日志。
_DRIVE_TASKS: set[asyncio.Task] = set()


def _on_drive_done(task: asyncio.Task) -> None:
    _DRIVE_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        # _drive_run 内部已经把异常转成 workflow.failed 事件落库了，
        # 这里再记一条日志，方便排查「运行记录状态不对」的问题
        log.error("工作流运行任务异常退出：%s", exc, exc_info=exc)


def get_active_run(run_id: int) -> Optional[ActiveRun]:
    return _ACTIVE_RUNS.get(int(run_id))


def count_today_app_runs(db: Session, tenant_id: int, app_id: int) -> int:
    """当日该应用已产生的运行条数。

    用数据库的 CURRENT_DATE 对齐 created_at 的时区，避免 Python 本地时间与
    MySQL/SQLite 的 NOW() 时区不一致导致跨日统计错位。口径只有这一处：
    预检与临界区内的权威判定都走它。
    """
    return int(
        db.scalar(
            select(func.count())
            .select_from(WfWorkflowRun)
            .where(
                WfWorkflowRun.tenant_id == int(tenant_id),
                WfWorkflowRun.app_id == int(app_id),
                func.date(WfWorkflowRun.created_at) == func.current_date(),
            )
        )
        or 0
    )


# ============================================================
# DB 持久化（同步函数，经 to_thread 调用；每个函数自持会话）
# ============================================================
def _db_create_run(
    tenant_id: int, workflow_id: int, user_id: int, source: str, trigger: str,
    inputs: dict[str, Any], node_count: int, workflow_version_id: Optional[int],
    payload_scope: Optional[dict[str, Any]] = None,
    app_id: Optional[int] = None,
    conversation_id: Optional[int] = None,
    daily_run_limit: Optional[int] = None,
    client_key: Optional[str] = None,
    status: str = "running",
) -> int:
    with SessionLocal() as db:  # type: ignore[call-arg]
        # 应用日限额的权威判定：计数与建 run 行落在同一个会话里，且整个函数
        # 由 start_run 在 _START_LOCK 内调用 —— 「检查 → 建行」之间不再有并发
        # 缝隙（应用层的 _preflight_daily_quota 只查不写，并发请求会同时穿过
        # 它的检查）。生效范围与 _START_LOCK 一致：单进程内。多副本部署需要
        # DB 行锁或 Redis 计数器才能跨副本收口。
        if daily_run_limit and daily_run_limit > 0 and app_id:
            if count_today_app_runs(db, tenant_id, int(app_id)) >= int(daily_run_limit):
                raise AppDailyRunLimitError(int(daily_run_limit))
        run = WfWorkflowRun(
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            app_id=app_id,
            conversation_id=conversation_id,
            client_key=client_key,
            workflow_version_id=workflow_version_id,
            source=source,
            trigger=trigger,
            status=status,
            inputs=inputs,
            payload_scope_json=payload_scope,
            node_count=node_count,
            created_by=user_id,
        )
        db.add(run)
        db.commit()
        return run.id


def _db_mark_running(run_id: int) -> None:
    """排队中的运行被 worker 领走后，把状态推进到 running。"""
    with SessionLocal() as db:  # type: ignore[call-arg]
        run = db.get(WfWorkflowRun, int(run_id))
        if run is None:
            return
        if str(run.status or "") in {"queued", "running"}:
            run.status = "running"
            db.commit()


def mark_run_failed(run_id: int, error_code: str, error_message: str) -> None:
    """把一次运行直接收口成失败。用于 worker 崩溃/看门狗兜底。

    已经是终态的记录不再改动，避免把 completed 覆盖成 failed。
    """
    with SessionLocal() as db:  # type: ignore[call-arg]
        run = db.get(WfWorkflowRun, int(run_id))
        if run is None:
            return
        if str(run.status or "") in {"completed", "failed", "stopped"}:
            return
        run.status = "failed"
        run.error_code = str(error_code or "RUNTIME_ERROR")[:64]
        run.error_message = str(error_message or "")[:2000]
        run.finished_at = datetime.now()
        db.commit()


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
            # 节点级 inputs 是**变量解析之后**的快照（执行器 metadata["inputs"]），
            # HTTP / 工具节点的请求头与 URL、文档节点的下载地址都在里面，
            # 而这张表对同租户所有成员开放。落到库里的必须是脱敏版本（审计 #10）。
            # outputs 不动：它是下游真正消费的数据。
            row.inputs = redact_obj(p["inputs"])
        if "outputs" in p and p["outputs"] is not None:
            row.outputs = p["outputs"]
        if p.get("error"):
            row.error_message = redact_secrets(str(p["error"]))
        tokens = p.get("total_tokens")
        if tokens:
            row.total_tokens = int(tokens)
        # 输入/输出拆分单独判空：0 是合法值，用真值判断会把「明确为 0」吞掉
        if p.get("prompt_tokens") is not None:
            row.prompt_tokens = int(p["prompt_tokens"])
        if p.get("completion_tokens") is not None:
            row.completion_tokens = int(p["completion_tokens"])
        if isinstance(p.get("execution_metadata"), dict):
            # 这份 metadata 里**内嵌**了同一个 inputs 子字典（引擎把
            # result.metadata 整体放进 execution_metadata），所以它也要脱敏，
            # 否则上面的处理会被这一列原样带回来（审计 #10）。
            row.execution_metadata = redact_obj(p["execution_metadata"])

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
            log_row.inputs = redact_obj(p["inputs"])
        if "outputs" in p and p["outputs"] is not None:
            log_row.outputs = p["outputs"]
        if p.get("error_code"):
            log_row.error_type = str(p["error_code"])
        if p.get("error"):
            log_row.error_message = redact_secrets(str(p["error"]))
        if p.get("stack_trace"):
            # capture_stack 已经脱过一次；这里再走一遍是防御性的（事件也可能由
            # 其它生产者构造），对已掩码的文本是幂等的（安全审计 #10）
            log_row.stack_trace = redact_secrets(str(p["stack_trace"]))
        if p.get("error_suggestion"):
            log_row.error_suggestion = str(p["error_suggestion"])
        if isinstance(p.get("error_detail"), dict):
            # 自由上下文里可能出现 URL 上的令牌、上游响应片段等（审计 #10）
            log_row.error_detail = redact_obj(p["error_detail"])
        if p.get("elapsed_time") is not None:
            log_row.execution_time_ms = int(float(p["elapsed_time"]) * 1000)
        if p.get("retry_count") is not None:
            log_row.retry_count = int(p["retry_count"])
        tokens = p.get("total_tokens")
        if tokens:
            log_row.total_tokens = int(tokens)
        # 同 wf_node_executions：诊断明细表也补上输入/输出拆分
        if p.get("prompt_tokens") is not None:
            log_row.prompt_tokens = int(p["prompt_tokens"])
        if p.get("completion_tokens") is not None:
            log_row.completion_tokens = int(p["completion_tokens"])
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
        run.error_message = (
            redact_secrets(str(p["error"])) if p.get("error") else p.get("error")
        )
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
    # 是否已看到引擎发出的终态事件（审计 B7：引擎本就发 stopped，这里据此省掉重复补发）
    saw_terminal = False

    def on_event(event: WorkflowEvent) -> None:
        nonlocal saw_terminal
        # 给持久化事件补 tenant_id（node 事件里没有）
        if event.type.startswith("node."):
            event.payload.setdefault("tenant_id", tenant_id)
        handle.emit(event)
        if event.type != "node.delta":
            persist_queue.put_nowait(event)
        if event.type in ("workflow.completed", "workflow.failed", "workflow.stopped"):
            saw_terminal = True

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
        try:
            result = await engine.run()
            # 兜底落库最终状态：只在引擎因异常没发终态事件时才补发，
            # stop 场景 engine.run 内部已经发过 stopped（审计 B7，不再双发）
            if result.status == "stopped" and not saw_terminal:
                persist_queue.put_nowait(
                    WorkflowEvent("workflow.stopped", {
                        "run_id": handle.run_id, "status": "stopped",
                        "elapsed_time": result.elapsed_time, "total_tokens": result.total_tokens,
                    })
                )
        except asyncio.CancelledError:
            # 进程收尾/主动取消：交给下面的 finally 收口，不在这里补事件
            raise
        except Exception as exc:  # noqa: BLE001
            # 引擎自身抛异常（注意：**节点**失败在引擎内部就已归集成 failed 结果，
            # 不会走到这里）。少了这层兜底会出三个连环问题：
            #   1) 异常穿透出去，没有任何终止事件落库 → 运行记录永远停在 running；
            #   2) SSE 收不到终止事件 → 一直发 ping 不收尾，调试面板永不结束；
            #   3) 阻塞式 /run 等 finished 事件，也永远返回不了。
            # 而且任务是用 create_task 起的、没保存引用，异常只会被静默吞掉
            # （日志里一句 "Task exception was never retrieved"）。
            log.exception("工作流运行异常（引擎级）：run_id=%s", handle.run_id)
            info = classify(exc)
            persist_queue.put_nowait(
                WorkflowEvent("workflow.failed", {
                    "run_id": handle.run_id,
                    "status": "failed",
                    "error": info.message,
                    "error_code": info.code,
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


async def create_queued_run(
    *,
    graph_dsl: dict[str, Any],
    inputs: dict[str, Any],
    tenant_id: int,
    user_id: int,
    workflow_id: int,
    source: str,
    trigger: str,
    workflow_version_id: Optional[int] = None,
    app_id: Optional[int] = None,
    conversation_id: Optional[int] = None,
    daily_run_limit: Optional[int] = None,
    client_key: Optional[str] = None,
) -> int:
    """只建一条「排队中」的运行记录，不启动引擎。

    真正执行由 runtime-worker 领单后调用 `start_run(existing_run_id=...)`。
    这样 API 进程可以在几十毫秒内返回/开始转发事件，不被长任务占住。
    """
    graph = parse_graph(graph_dsl)
    from app.services.workflow_run_access import collect_payload_scope

    payload_scope = collect_payload_scope(graph_dsl, inputs)
    async with _START_LOCK:
        return await asyncio.to_thread(
            _db_create_run,
            tenant_id, workflow_id, user_id, source, trigger,
            inputs, len(graph.nodes), workflow_version_id, payload_scope, app_id,
            conversation_id, daily_run_limit, client_key, "queued",
        )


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
    app_id: Optional[int] = None,
    stream: bool = False,
    conversation_id: Optional[int] = None,
    conversation_history: Optional[list[dict[str, Any]]] = None,
    long_memory: Optional[list[str]] = None,
    daily_run_limit: Optional[int] = None,
    client_key: Optional[str] = None,
    # 排队执行：run 行已由 create_queued_run 建好，这里只负责执行
    existing_run_id: Optional[int] = None,
    # 事件外发口：worker 注入「写 Redis 运行日志」的回调
    event_sink: Optional[Callable[[WorkflowEvent], None]] = None,
) -> ActiveRun:
    """创建运行记录并启动后台引擎。抛出 WorkflowDSLError 交给调用方转 400。

    `daily_run_limit` 是应用维度的当日运行上限（0 / None 表示不限制）；它必须在
    `_START_LOCK` 临界区内判定，所以只能在这里传给 `_db_create_run`。
    """
    graph = parse_graph(graph_dsl)
    # 运行正文的权限范围必须和运行记录一起落库：后来改图/删库都不能改变
    # “这次运行到底碰过哪些知识库和上传文件”。
    from app.services.workflow_run_access import collect_payload_scope

    payload_scope = collect_payload_scope(graph_dsl, inputs)
    # 并发上限（审计 #11）：先拦下来，别先建 run 行再失败 —— 否则运行历史里会
    # 留下一堆永远停在 running 的空记录。0 / 负数表示不限制。
    # 用 _START_LOCK 把「检查 → 建行 → 登记」串成临界区（审计 D2），并发请求
    # 不会再同时穿过检查造成短暂超限。
    # 应用日限额同样收口在这把锁里：判定放进 _db_create_run，与建 run 行同一个
    # 会话，避免「先 count 再 insert」在并发下被多个请求同时穿过。
    async with _START_LOCK:
        limit = int(getattr(settings, "WORKFLOW_MAX_CONCURRENT_RUNS", 0) or 0)
        if limit > 0 and len(_ACTIVE_RUNS) >= limit:
            raise WorkflowRunLimitError(
                f"同时进行的运行数已达上限（{limit}），请等现有运行结束后再试"
            )
        if existing_run_id is None:
            run_id = await asyncio.to_thread(
                _db_create_run,
                tenant_id, workflow_id, user_id, source, trigger,
                inputs, len(graph.nodes), workflow_version_id, payload_scope, app_id,
                conversation_id, daily_run_limit, client_key, "running",
            )
        else:
            # 排队执行：行已经在 create_queued_run 建好，这里只把状态推进到 running
            run_id = int(existing_run_id)
            await asyncio.to_thread(_db_mark_running, run_id)
        handle = ActiveRun(run_id, sink=event_sink)
        _ACTIVE_RUNS[run_id] = handle

    # 执行引擎：默认 LangGraph（settings.WORKFLOW_ENGINE），native 用于灰度/回退
    engine_cls = LangGraphEngine if settings.WORKFLOW_ENGINE == "langgraph" else GraphEngine
    engine = engine_cls(
        graph,
        inputs,
        run_id=str(run_id),
        tenant_id=tenant_id,
        # 发起人：节点要按「调用方」做数据权限过滤时用它（知识检索节点必须）
        user_id=user_id,
        # 上传资产按 tenant + workflow 复核，不能只信运行输入里的 id
        workflow_id=workflow_id,
        stream=stream,
        conversation_history=conversation_history,
        long_memory=long_memory,
    )
    handle.engine = engine
    task = asyncio.create_task(_drive_run(handle, engine, tenant_id))
    _DRIVE_TASKS.add(task)
    task.add_done_callback(_on_drive_done)
    return handle


# ============================================================
# 单节点沙箱试跑（不落库）
# ============================================================
async def test_node(
    node_type: str,
    data: dict[str, Any],
    inputs: dict[str, Any],
    *,
    features: Optional[dict[str, Any]] = None,
    tenant_id: Optional[int] = None,
    user_id: Optional[int] = None,
    stream: bool = False,
) -> dict[str, Any]:
    from app.core.workflow_engine.dsl import GraphSpec, NodeSpec
    from app.core.workflow_engine.executors.assigner import GLOBAL_NS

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
    graph = GraphSpec(nodes={node.id: node}, edges=[], start_id=node.id, end_ids=[],
                      features=features or {})
    pool = pool_from_inputs(inputs)
    # 全局变量：试跑临时造的单节点图默认没有 features，赋值节点会因为「目标变量未声明」
    # 必失败、引用 {{#_global.x#}} 的节点也会报「变量引用不存在」。这里按调用方传来的声明
    # 把初始值灌进 _global 命名空间，口径与整图运行的 engine._init_global_variables 一致
    # （只认 {name, value} 齐全的条目；脏数据静默跳过，不因此让试跑失败）。
    declared = (features or {}).get("global_variables")
    if isinstance(declared, list):
        globals_map = {
            str(item["name"]): item.get("value")
            for item in declared
            if isinstance(item, dict) and item.get("name")
        }
        if globals_map:
            pool.set_node_outputs(GLOBAL_NS, globals_map)
    deltas: list[str] = []

    ctx = NodeExecutionContext(
        run_id="node-test",
        tenant_id=tenant_id,
        user_id=user_id,
        node=node,
        graph=graph,
        pool=pool,
        inputs=inputs,
        emit_delta=deltas.append,
        stream_enabled=stream,
    )
    # 试跑与整图口径一致：文档提取用 parse_timeout 作为整节点超时，其余节点用
    # timeout（类型默认值见 NODE_TYPE_DEFAULT_TIMEOUT，上限 600s），而不是
    # 写死固定值（审计 A5）
    from app.core.workflow_engine.engine import (
        DEFAULT_NODE_TIMEOUT,
        MAX_NODE_TIMEOUT,
        NODE_TYPE_DEFAULT_TIMEOUT,
    )

    timeout_field = "parse_timeout" if node_type == "document_extractor" else "timeout"
    try:
        timeout = float(data.get(timeout_field))
    except (TypeError, ValueError):
        timeout = NODE_TYPE_DEFAULT_TIMEOUT.get(node_type, DEFAULT_NODE_TIMEOUT)
    timeout = max(1.0, min(timeout, MAX_NODE_TIMEOUT))

    t0 = time.monotonic()
    # 与整图运行同一口径：需要内部归因的节点（LLM 类、能力调用）外层多留一点缓冲，
    # 让执行器的 TOOL_TIMEOUT_ERROR / LLM_TIMEOUT 先抛出来（缺陷 DEF-02 / Q8）。
    # 单节点试跑过去只有裸 wait_for，用户配 3s 就只能看到「节点试跑超时」。
    from app.core.workflow_engine.engine import GRACE_NODE_TYPES, TIMEOUT_GRACE_SECONDS

    wait_timeout = (
        timeout + TIMEOUT_GRACE_SECONDS if node_type in GRACE_NODE_TYPES else timeout
    )
    try:
        result = await asyncio.wait_for(executor.execute(ctx), timeout=wait_timeout)
    except asyncio.TimeoutError:
        suffix = (
            f"（含 {TIMEOUT_GRACE_SECONDS:g} 秒收尾缓冲，实际等了 {wait_timeout:g} 秒）"
            if wait_timeout != timeout
            else ""
        )
        raise TimeoutError(
            f"节点试跑超时（{node_type}，{timeout:g} 秒）{suffix}："
            "在限定时间内没有返回完整结果"
        )
    except ClassifiedError as exc:
        from app.core.workflow_engine.errors import capture_stack

        # 失败也把已经发生的 token 用量带回去（缺陷 D5）：模型调用成功、
        # 但后续解析/必填校验失败时，本次推理是真实花掉的成本
        failed_usage = getattr(exc, "usage", None)
        return {
            "status": "failed",
            "outputs": {},
            "metadata": {"error_detail": exc.detail},
            "elapsed_time": round(time.monotonic() - t0, 4),
            "total_tokens": int(getattr(failed_usage, "total_tokens", 0) or 0),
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
