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
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

# 单块最大字符数。原来用 `(.{1,48})(?:\s|$)` 做正则切块，那是错的：
# 该正则要求每块后面**必须**跟一个空白或串尾，于是「没有任何空白的文本」
# （中文回答就是典型——中文不用空格分词）只有最后一次匹配能成立，
# findall 会把前面几十上百个字符整段丢掉，前端流式回答区于是只显示末尾一小截。
_CHUNK_SIZE = 48
_WHITESPACE = " \t\n\r\u3000"


def _split_chunks(text: str, size: int = _CHUNK_SIZE) -> list[str]:
    """把文本切成不超过 size 个字符的块，优先在空白处断开。

    保证 `"".join(_split_chunks(t)) == t`：只做切分、不丢字符。没有空白可断时
    就按 size 硬切（中文长句即此情形），而不是像旧实现那样把前面的内容跳过。
    """
    if size < 1:
        size = 1
    chunks: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if len(buf) < size:
            continue
        # 到达上限：在本块内找最后一个空白断开（保留该空白，字符不丢）；
        # 找不到（或空白正好在块首）就整块切出去
        cut = max((buf.rfind(w) for w in _WHITESPACE), default=-1)
        if cut > 0:
            chunks.append(buf[: cut + 1])
            buf = buf[cut + 1 :]
        else:
            chunks.append(buf)
            buf = ""
    if buf:
        chunks.append(buf)
    return chunks


class AnswerExecutor(NodeExecutor):
    node_type = "answer"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        rendered = str(ctx.resolve(ctx.get("answer") or ""))
        want_stream = ctx.stream_enabled and ctx.get("stream", True) is not False

        if want_stream and rendered:
            # 按小块推送，模拟打字机效果（与 LLM 增量共用前端渲染通道）
            for chunk in _split_chunks(rendered):
                ctx.emit_delta(chunk)
                ctx.emit_event("answer", {"chunk": chunk})

        return NodeExecutionResult(
            outputs={"answer": rendered},
            metadata={"inputs": {"answer": rendered}, "stream": want_stream, "char_count": len(rendered)},
        )
