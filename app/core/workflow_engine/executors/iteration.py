"""
迭代节点（Iteration）：对数组输入循环执行内嵌子图。

配置：
{
    "items": "{{#code_1.list#}}",      // 数组输入（变量引用）
    "subgraph": {                       // 内嵌子图（含自己的 start/end）
        "nodes": [...], "edges": [...]
    },
    "concurrency": 3,                   // 并发上限（1-10）
    "timeout": 60,                      // 单项子图超时（秒）
    "error_policy": "terminate",        // terminate=任一项失败即失败 / skip=失败项记错误继续
    "context": {"sys": "{{#agg_1.sys#}}"}  // 可选：循环体外变量按值带入每一项子图
}

语义：
- 子图以 {"item": 元素, "index": 序号} 作为 start 输入，每个元素一次独立执行；
- 输出 results = 每项 end 节点输出数组（skip 策略下失败项为 {"__error__": ...}）；
- 子图事件以打点日志形式汇入迭代节点的 step_logs（可观测性全覆盖）。
"""
import asyncio
from typing import Any

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_DEFAULT_CONCURRENCY = 1
_MAX_CONCURRENCY = 10
_DEFAULT_TIMEOUT = 120.0
_MAX_TIMEOUT = 600.0
_MAX_ITEMS = 1000


class IterationExecutor(NodeExecutor):
    node_type = "iteration"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        from app.core.workflow_engine import GraphEngine, parse_graph
        # 子图调度器：默认 GraphEngine；LangGraph 引擎通过 ctx.engine_factory 注入自己，
        # 使迭代子图也走 LangGraph（两种调度器构造签名一致）
        sub_engine_cls = ctx.engine_factory or GraphEngine

        items = ctx.resolve(ctx.get("items"))
        if not isinstance(items, list):
            raise ClassifiedError(
                ErrorCode.ITERATION_INPUT_NOT_LIST,
                f"迭代输入必须是数组，实际为 {type(items).__name__}",
                suggestion="检查 items 引用的上游变量确实是数组（可用列表操作节点整理，或在代码节点中包装成列表）。",
                detail={"actual_type": type(items).__name__},
            )
        input_count = len(items)
        truncated = input_count > _MAX_ITEMS
        if truncated:
            # 审计 B3：此前超 1000 项静默截断，用户不知道只跑了前 1000 —— 补警告与元数据
            ctx.emit_log(
                "warn",
                f"迭代输入共 {input_count} 项，超过上限 {_MAX_ITEMS}，仅处理前 {_MAX_ITEMS} 项",
            )
            items = items[:_MAX_ITEMS]

        sub_dsl = ctx.get("subgraph")
        if not isinstance(sub_dsl, dict) or not sub_dsl.get("nodes"):
            raise ClassifiedError(
                ErrorCode.SUBGRAPH_EXECUTION_FAILED,
                f"迭代节点 {ctx.node.id} 未配置子图",
                suggestion="在迭代节点配置中填写子图 nodes/edges（子图需包含自己的 start 与 end 节点）。",
            )
        graph = parse_graph(sub_dsl)

        try:
            concurrency = int(ctx.get("concurrency") or _DEFAULT_CONCURRENCY)
        except (TypeError, ValueError):
            concurrency = _DEFAULT_CONCURRENCY
        concurrency = max(1, min(concurrency, _MAX_CONCURRENCY))
        try:
            timeout = float(ctx.get("timeout") or _DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            timeout = _DEFAULT_TIMEOUT
        timeout = max(1.0, min(timeout, _MAX_TIMEOUT))
        policy = str(ctx.get("error_policy") or "terminate")
        policy = policy if policy in ("terminate", "skip") else "terminate"

        semaphore = asyncio.Semaphore(concurrency)
        total = len(items)
        ctx.emit_log("info", f"迭代开始：共 {total} 项，并发 {concurrency}，策略 {policy}")

        # 记录已实例化的子图引擎：某一项失败要中止整节点时，必须把这些子图也停掉，
        # 否则它们会继续在后台跑（继续发 LLM / HTTP 请求、继续写事件）。
        sub_engines: list[Any] = []

        # 循环体引用的循环外变量按值取一次，再带给每个子图（子图不共享父级变量池）。
        context_refs = ctx.get("context") or {}
        shared_inputs: dict[str, Any] = {}
        if isinstance(context_refs, dict):
            for raw_name, raw_value in context_refs.items():
                name = str(raw_name or "").strip()
                if not name or name in ("item", "index"):
                    continue
                shared_inputs[name] = ctx.resolve(raw_value)

        async def run_one(index: int, item: Any) -> Any:
            async with semaphore:
                sub_engine = sub_engine_cls(
                    graph,
                    {"item": item, "index": index, **shared_inputs},
                    run_id=f"{ctx.run_id}:iter:{ctx.node.id}:{index}",
                    tenant_id=ctx.tenant_id,
                    # 子图也要带上发起人：否则子图里的知识检索节点会退化成「只按租户过滤」
                    user_id=ctx.user_id,
                    # 子图里的文档 / LLM 节点同样要能按 tenant + workflow 读取上传资产
                    workflow_id=ctx.workflow_id,
                    max_concurrency=1,
                    stream=False,
                    on_event=lambda event, _idx=index: _forward(ctx, _idx, event),
                )
                sub_engines.append(sub_engine)
                # 为什么不用 asyncio.wait_for：子引擎的 run() 会把 CancelledError
                # 当成「被停止」吞掉并正常返回（见 GraphEngine.run 的
                # `except asyncio.CancelledError -> return self.result`）。而
                # wait_for 到点后会 cancel 内部任务、**若该任务吞掉取消并正常返回
                # 就把它的返回值当成结果返回**（Python 3.11+ 起的行为，3.12 已实测
                # 复现）—— 于是这里的 `except asyncio.TimeoutError` 成了死代码，
                # 超时项带着 status="stopped" 的结果被当成「成功」计入，error_count
                # 永远是 0，用户看到的是「全部成功但结果不全」。
                # 改成显式判「到点还没跑完」：asyncio.wait 只看完成与否，
                # 与内部是否吞取消无关。
                sub_task = asyncio.ensure_future(sub_engine.run())
                done, _pending = await asyncio.wait({sub_task}, timeout=timeout)
                if not done:
                    sub_engine.stop()
                    sub_task.cancel()
                    # 等它收尾（run() 吞掉取消后立刻返回，不会久等），
                    # 避免留下幽灵任务继续发事件
                    await asyncio.gather(sub_task, return_exceptions=True)
                    if policy == "skip":
                        ctx.emit_log("error", f"子项 {index + 1}/{total} 超时（{timeout:g}s），按策略跳过")
                        return {"__error__": f"子图执行超时（{timeout:g}s）"}
                    raise ClassifiedError(
                        ErrorCode.ITERATION_TIMEOUT,
                        f"第 {index + 1} 项子图执行超时（{timeout:g}s）",
                        suggestion="增大迭代节点 timeout，或简化子图逻辑；也可把 error_policy 设为 skip 忽略超时项。",
                        detail={"index": index},
                    )
                result = sub_task.result()
                if result.status == "failed":
                    message = f"第 {index + 1} 项子图失败：{result.error}"
                    if policy == "skip":
                        ctx.emit_log("warn", message + "，按策略跳过")
                        return {"__error__": result.error or "子图执行失败", "__error_node__": result.error_node_id}
                    raise ClassifiedError(
                        ErrorCode.SUBGRAPH_EXECUTION_FAILED,
                        message,
                        suggestion="查看子图失败项的诊断（错误码与堆栈会在此节点日志中给出）；或把 error_policy 设为 skip。",
                        detail={"index": index, "error_node_id": result.error_node_id, "error_code": result.error_code},
                    )
                ctx.emit_log("info", f"子项 {index + 1}/{total} 完成")
                return result.outputs

        tasks = [asyncio.create_task(run_one(i, item)) for i, item in enumerate(items)]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            # terminate 策略下任一项抛错时，gather 会立刻把异常抛出来，但**其余子图
            # 任务仍在后台继续执行**——它们还在跑 LLM / HTTP、还在往外发事件，节点却
            # 已经失败返回了。这里显式停掉子图引擎、取消未完成任务并等它们收尾，
            # 保证「节点失败」之后没有任何幽灵执行。
            for engine in sub_engines:
                engine.stop()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        error_count = sum(1 for r in results if isinstance(r, dict) and "__error__" in r)
        return NodeExecutionResult(
            outputs={"results": list(results), "count": len(results), "error_count": error_count},
            metadata={
                "inputs": {"items_count": total, "concurrency": concurrency, "timeout": timeout, "error_policy": policy},
                "error_count": error_count,
                "truncated": truncated,
                "input_items": input_count,
            },
        )


def _forward(ctx: NodeExecutionContext, index: int, event) -> None:
    """把子图事件压缩为迭代节点的打点日志（限流：只记录节点级终态与失败）。"""
    etype = event.type
    if etype == "node.completed":
        status = event.payload.get("status")
        if status in ("failed", "skipped"):
            ctx.emit_log("warn" if status == "skipped" else "error",
                         f"[子项 {index + 1}] 节点 {event.payload.get('title')} {status}：{event.payload.get('error') or ''}")
    elif etype in ("workflow.failed", "workflow.stopped"):
        ctx.emit_log("error", f"[子项 {index + 1}] 子图终止：{event.payload.get('error') or etype}")
