"""
节点执行器基类与注册表。
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from app.core.workflow_engine.dsl import GraphSpec, NodeSpec
from app.core.workflow_engine.variables import VariablePool


@dataclass
class TokenUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass
class NodeExecutionContext:
    """传给执行器的运行上下文。"""

    run_id: str
    tenant_id: Optional[int]
    node: NodeSpec
    graph: GraphSpec
    pool: VariablePool
    #: 当前运行所属工作流。用户上传的输入资产按 tenant + workflow 复核；
    #: 单节点试跑没有工作流上下文（None），资产引用会被拒绝。
    workflow_id: Optional[int] = None
    #: **发起这次运行的人**（端点上的 `user.id`）。节点要按"调用方"做数据权限过滤时靠它
    #: —— 例如知识检索节点必须用**调用方的钥匙包**拼 Milvus 前置过滤，而不是"库自己的租户"
    #: （后者对任何调用方都恒成立，等于这条路径上隔离失效）。单节点试跑/程序化调用可能为 None。
    user_id: Optional[int] = None
    inputs: dict[str, Any] = field(default_factory=dict)
    #: 会话记忆：由应用层加载后传入。LLM 节点默认读取最近几轮；其余节点完全忽略。
    conversation_history: list[dict[str, str]] = field(default_factory=list)
    #: 长期记忆：由应用层从 agent-engine 召回后传入。有结果就注入 LLM 节点，
    #: 无开关；其余节点完全忽略。
    long_memory: list[str] = field(default_factory=list)
    # LLM 流式增量回调（整图流式运行时由引擎注入）
    emit_delta: Callable[[str], None] = lambda _text: None
    # 是否处于流式调试模式
    stream_enabled: bool = False
    # 节点内打点日志（写入 step_logs 并以 node.log 事件流式推送）
    emit_log: Callable[..., None] = lambda *args, **kwargs: None
    # 通用事件发射（如 answer 节点的流式回答事件）
    emit_event: Callable[[str, dict], None] = lambda _type, _payload: None
    # 子图执行器工厂：迭代节点用它实例化子图调度器（None = 默认 GraphEngine，
    # LangGraph 引擎会注入自己的工厂，使迭代子图也走 LangGraph）
    engine_factory: Any = None

    def resolve(self, value: Any) -> Any:
        return self.pool.resolve_value(value)

    def resolve_config(self, obj: Any) -> Any:
        return self.pool.resolve_config(obj)

    def get(self, key: str, default: Any = None) -> Any:
        return self.node.data.get(key, default)


@dataclass
class NodeExecutionResult:
    """执行器返回结果。outputs 必须是 JSON 可序列化 dict。"""

    outputs: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    usage: Optional[TokenUsage] = None


class NodeExecutor(ABC):
    """节点执行器。子类需设置 node_type 并实现 execute。"""

    node_type: str = ""

    @abstractmethod
    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        raise NotImplementedError

    def branch_taken(self, node: NodeSpec, result: NodeExecutionResult) -> Optional[str]:
        """条件分支节点返回选中的 sourceHandle；其余节点返回 None（所有出边激活）。"""
        return None
