"""
知识库检索节点执行器。

复用项目既有 RAG 检索设施（app/haystack/pipelines.search，按 kb_id 过滤的
bge-m3 + Milvus 向量检索），本模块只做编排，不改动任何既有检索代码。

节点配置（data）：
{
    "kb_id": 1,                    # 知识库 ID（知识中心创建）
    "query": "{{#start_1.query#}}",  # 检索语句（支持变量引用）
    "top_k": 5,                    # 返回条数（1-20）
    "score_threshold": 0.0,        # 相似度阈值（可选，低于该分数的命中被过滤）
    "max_chars": 10000,            # 单条命中文本最大长度（MaxKB 对齐项）
}

输出变量：
- results: 命中列表 [{text, score, kb_id, filename, media_type, ...}]
- count:   命中条数
- context: 拼接后的引用上下文（可直接喂给 LLM 节点的提示词）
"""
import asyncio
from typing import Any

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_DEFAULT_TOP_K = 5
_MAX_TOP_K = 20
_DEFAULT_MAX_CHARS = 10000


def _do_search(query: str, kb_id: int, top_k: int) -> list[dict[str, Any]]:
    """实际检索（可注入替换以便测试）。haystack 未安装时抛出可分类错误。"""
    try:
        from app.haystack.pipelines import search as haystack_search
    except ImportError as exc:
        raise RuntimeError(
            "向量检索组件不可用（haystack/milvus 未安装或配置缺失），无法执行知识库检索"
        ) from exc
    return haystack_search(query, top_k=top_k, kb_id=kb_id)


def _check_kb(kb_id: int) -> None:
    """校验知识库存在且未删除（KB 为项目级全局资源，见交付文档边界说明）。"""
    from sqlalchemy.orm import Session

    from app.db.session import SessionLocal
    from app.models.knowledge import KnowledgeBase

    with SessionLocal() as db:  # type: ignore[call-arg]
        kb = db.get(KnowledgeBase, kb_id)
        if kb is None or kb.is_deleted:
            raise ValueError(f"知识库 {kb_id} 不存在或已删除")


class KnowledgeRetrievalExecutor(NodeExecutor):
    node_type = "knowledge_retrieval"

    async def execute(self, ctx: NodeExecutionContext) -> NodeExecutionResult:
        config = ctx.resolve_config(
            {
                "kb_id": ctx.get("kb_id"),
                "query": ctx.get("query") or "",
            }
        )
        try:
            kb_id = int(config.get("kb_id"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"知识库检索节点 {ctx.node.id} 的 kb_id 非法：{config.get('kb_id')!r}") from exc
        query = str(config.get("query") or "").strip()
        if not query:
            raise ValueError(f"知识库检索节点 {ctx.node.id} 的检索语句为空")

        try:
            top_k = int(ctx.get("top_k", _DEFAULT_TOP_K))
        except (TypeError, ValueError):
            top_k = _DEFAULT_TOP_K
        top_k = max(1, min(top_k, _MAX_TOP_K))

        try:
            threshold = float(ctx.get("score_threshold") or 0.0)
        except (TypeError, ValueError):
            threshold = 0.0
        try:
            max_chars = int(ctx.get("max_chars") or _DEFAULT_MAX_CHARS)
        except (TypeError, ValueError):
            max_chars = _DEFAULT_MAX_CHARS

        await asyncio.to_thread(_check_kb, kb_id)
        raw_hits = await asyncio.to_thread(_do_search, query, kb_id, top_k)

        hits: list[dict[str, Any]] = []
        for hit in raw_hits:
            if not isinstance(hit, dict):
                continue
            score = float(hit.get("score") or 0.0)
            if threshold > 0 and score < threshold:
                continue
            item = dict(hit)
            item["score"] = round(score, 6)
            text = str(item.get("text") or "")
            if len(text) > max_chars:
                item["text"] = text[:max_chars]
                item["text_truncated"] = True
            hits.append(item)

        context = "\n\n---\n\n".join(f"[{i + 1}] {h.get('filename', '')}：{h.get('text', '')}" for i, h in enumerate(hits))
        if len(context) > max_chars * len(hits or [1]):
            context = context[: max_chars * max(len(hits), 1)]

        return NodeExecutionResult(
            outputs={"results": hits, "count": len(hits), "context": context},
            metadata={
                "inputs": {"kb_id": kb_id, "query": query, "top_k": top_k,
                           "score_threshold": threshold, "max_chars": max_chars},
                "kb_id": kb_id,
                "raw_hit_count": len(raw_hits),
                "filtered_by_threshold": len(raw_hits) - len(hits),
            },
        )
