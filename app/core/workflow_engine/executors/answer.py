"""
直接回复节点（Answer）：把回复模板渲染成文本，写入 answer 输出。

配置：
{
    "answer": "根据 {{#llm_1.text#}} 生成回答"   // 模板（支持变量引用）
}

输出：{answer: 渲染后的完整文本}，供结束节点等下游引用。

注意：本节点不做流式推送。真实的内容流只存在于 LLM 节点（在生成过程中逐 token
推 answer 事件，见 executors/llm.py）；本节点执行时上游早已完成，手里只有完整
文本，切块推送只是假流式——该机制已移除。
"""
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)


class AnswerExecutor(NodeExecutor):
    node_type = "answer"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        rendered = str(ctx.resolve(ctx.get("answer") or ""))
        # 画布节点卡片展示渲染结果（调试用），与 LLM 非流式路径的行为一致；
        # 不再向 answer 事件通道推送——那会与 LLM 节点的真流式重复
        ctx.emit_delta(rendered)

        return NodeExecutionResult(
            outputs={"answer": rendered},
            metadata={"inputs": {"answer": rendered}, "char_count": len(rendered)},
        )
