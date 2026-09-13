"""
执行器注册表。
"""
from app.core.workflow_engine.executors.aggregator_template import (
    TemplateExecutor,
    VariableAggregatorExecutor,
)
from app.core.workflow_engine.executors.answer import AnswerExecutor
from app.core.workflow_engine.executors.assigner import VariableAssignerExecutor
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
    TokenUsage,
)
from app.core.workflow_engine.executors.classifier import QuestionClassifierExecutor
from app.core.workflow_engine.executors.code import CodeExecutor
from app.core.workflow_engine.executors.document import DocumentExtractorExecutor
from app.core.workflow_engine.executors.extractor import ParameterExtractorExecutor
from app.core.workflow_engine.executors.http import HttpExecutor
from app.core.workflow_engine.executors.if_else import IfElseExecutor
from app.core.workflow_engine.executors.iteration import IterationExecutor
from app.core.workflow_engine.executors.knowledge import KnowledgeRetrievalExecutor
from app.core.workflow_engine.executors.list_operator import ListOperatorExecutor
from app.core.workflow_engine.executors.llm import LlmExecutor
from app.core.workflow_engine.executors.start_end import EndExecutor, StartExecutor
from app.core.workflow_engine.executors.tool_call import ToolCallExecutor

_REGISTRY: dict[str, NodeExecutor] = {}


def _register(executor: NodeExecutor) -> None:
    if not executor.node_type:
        raise ValueError(f"{type(executor).__name__} 未设置 node_type")
    _REGISTRY[executor.node_type] = executor


for _cls in (
    StartExecutor,
    EndExecutor,
    LlmExecutor,
    CodeExecutor,
    HttpExecutor,
    IfElseExecutor,
    VariableAggregatorExecutor,
    TemplateExecutor,
    KnowledgeRetrievalExecutor,
    IterationExecutor,
    VariableAssignerExecutor,
    QuestionClassifierExecutor,
    ParameterExtractorExecutor,
    DocumentExtractorExecutor,
    ListOperatorExecutor,
    ToolCallExecutor,
    AnswerExecutor,
):
    _register(_cls())


def get_executor(node_type: str) -> NodeExecutor:
    executor = _REGISTRY.get(node_type)
    if executor is None:
        raise KeyError(f"节点类型 {node_type!r} 没有对应的执行器")
    return executor


def supported_node_types() -> list[str]:
    return sorted(_REGISTRY.keys())


__all__ = [
    "CodeExecutor",
    "EndExecutor",
    "HttpExecutor",
    "IfElseExecutor",
    "KnowledgeRetrievalExecutor",
    "LlmExecutor",
    "NodeExecutionContext",
    "NodeExecutionResult",
    "NodeExecutor",
    "StartExecutor",
    "TemplateExecutor",
    "TokenUsage",
    "VariableAggregatorExecutor",
    "get_executor",
    "supported_node_types",
]
