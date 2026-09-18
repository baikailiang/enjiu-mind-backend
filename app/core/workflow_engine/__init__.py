"""
工作流图引擎（workflow engine）。

纯 asyncio 调度内核 + 各节点执行器。不依赖数据库：
- 引擎通过 EventSink 回调对外发事件；
- 持久化由 app/core/workflow_engine/runner.py 负责。

节点变量引用语法：{{#node_id.var.path#}}
"""
from app.core.workflow_engine.dsl import (
    EdgeSpec,
    GraphSpec,
    NodeSpec,
    WorkflowDSLError,
    detect_cycle,
    node_output_schema,
    parse_graph,
    topological_order,
    upstream_variables,
    validate_graph,
)
from app.core.workflow_engine.engine import GraphEngine, NodeState, RunResult
from app.core.workflow_engine.langgraph_engine import LangGraphEngine
from app.core.workflow_engine.events import WorkflowEvent, WorkflowEventType
from app.core.workflow_engine.variables import VariablePool

__all__ = [
    "EdgeSpec",
    "GraphEngine",
    "GraphSpec",
    "LangGraphEngine",
    "NodeSpec",
    "NodeState",
    "RunResult",
    "VariablePool",
    "WorkflowDSLError",
    "WorkflowEvent",
    "WorkflowEventType",
    "detect_cycle",
    "node_output_schema",
    "parse_graph",
    "topological_order",
    "upstream_variables",
    "validate_graph",
]
