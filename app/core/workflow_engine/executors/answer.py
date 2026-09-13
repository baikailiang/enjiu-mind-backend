"""
直接回复节点（Answer / Chatflow 模式）：图执行中途向客户端流式推送文本。

配置：
{
    "answer": "根据 {{#llm_1.text#}} 生成回答",   // 模板（支持变量引用）
    "stream": true                                  // 逐块推送到 SSE answer 事件
}

输出：{answer: 渲染后的完整文本}。SSE 事件流：
- answer 事件（node_id + chunk）：前端回答区流式拼装；
- node.delta：同时渲染到画布节点卡片上。
"""
import re

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_CHUNK_SPLIT = re.compile(r"(.{1,48})(?:\s|$)", re.S)


class AnswerExecutor(NodeExecutor):
    node_type = "answer"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        rendered = str(ctx.resolve(ctx.get("answer") or ""))
        want_stream = ctx.stream_enabled and ctx.get("stream", True) is not False

        if want_stream and rendered:
            # 按小块推送，模拟打字机效果（与 LLM 增量共用前端渲染通道）
            for chunk in _CHUNK_SPLIT.findall(rendered):
                ctx.emit_delta(chunk)
                ctx.emit_event("answer", {"chunk": chunk})

        return NodeExecutionResult(
            outputs={"answer": rendered},
            metadata={"inputs": {"answer": rendered}, "stream": want_stream, "char_count": len(rendered)},
        )
