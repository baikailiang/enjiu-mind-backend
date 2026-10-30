"""
工作流执行事件定义（SSE 的消息源）。
"""
import time
from dataclasses import dataclass, field
from typing import Any


class WorkflowEventType:
    WORKFLOW_STARTED = "workflow.started"
    WORKFLOW_COMPLETED = "workflow.completed"
    WORKFLOW_FAILED = "workflow.failed"
    WORKFLOW_STOPPED = "workflow.stopped"
    NODE_STARTED = "node.started"
    NODE_DELTA = "node.delta"
    NODE_LOG = "node.log"
    NODE_COMPLETED = "node.completed"
    ANSWER = "answer"
    #: LLM 的思考过程增量（reasoning_content）。节点级事件，按 node_id 区分。
    REASONING = "reasoning"


@dataclass
class WorkflowEvent:
    """引擎事件。type 见 WorkflowEventType，payload 为 JSON 可序列化 dict。"""

    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_sse_dict(self) -> dict[str, Any]:
        return {"event": self.type, "data": self.payload, "ts": self.ts}


EventCallback = Any  # Callable[[WorkflowEvent], None]；引擎内以回调方式通知宿主（runner/SSE）
