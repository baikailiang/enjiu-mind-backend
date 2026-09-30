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
from typing import Optional, Any

from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_DEFAULT_TOP_K = 5
_MAX_TOP_K = 20
_DEFAULT_MAX_CHARS = 10000


def _do_search(
    query: str, kb_id: int, top_k: int, tenant_id: Optional[int] = None
) -> list[dict[str, Any]]:
    """实际检索（可注入替换以便测试）。haystack 未安装时抛出可分类错误。

    查询向量用该知识库实际使用的向量模型（显式配置优先，其次模型中心默认，
    都没有时传 None 走 settings 环境配置）：查询向量和库里的向量必须同源，
    知识库选了非默认维度的模型时，检索也随之路由到对应维度的集合。
    """
    try:
        from app.haystack.pipelines import search as haystack_search
    except ImportError as exc:
        raise RuntimeError(
            "向量检索组件不可用（haystack/milvus 未安装或配置缺失），无法执行知识库检索"
        ) from exc
    embedding_config = _resolve_kb_embedding_config(kb_id)
    permission = _kb_tenant_filter(kb_id, tenant_id)
    return haystack_search(
        query, top_k=top_k, kb_id=kb_id, embedding_config=embedding_config,
        permission=permission,
    )


def _kb_tenant_filter(kb_id: int, tenant_id: Optional[int] = None) -> Optional[str]:
    """Milvus 前置过滤片段。

    **必须用「调用方租户」过滤，而不是「库自身租户」。** 用库自身租户拼出来的
    条件对任何调用方都恒成立（库当然属于它自己），等于这条路径上租户隔离完全失效；
    配合 `_check_kb` 只校验「存在」，租户 A 就能在 DSL 里填租户 B 的 kb_id 读到 B 的
    库全文（安全审计 F-005）。

    这里与主 RAG 路径（`permission_service.milvus_prefilter`）对齐：都以
    `tenant_id == 调用方租户` 为前提过滤。

    拿不到调用方租户时（如单节点试跑 `/nodes/test`）退回库自身租户 —— 那是
    单节点调试场景，没有真实租户上下文，保持原有的兜底行为。
    """
    if tenant_id is not None:
        return f"tenant_id == {int(tenant_id)}"

    from app.db.session import SessionLocal
    from app.models.knowledge import KnowledgeBase

    try:
        with SessionLocal() as db:  # type: ignore[call-arg]
            kb = db.get(KnowledgeBase, kb_id)
            kb_tenant = getattr(kb, "tenant_id", None) if kb is not None else None
        if kb_tenant is None:
            return None
        return f"tenant_id == {int(kb_tenant)}"
    except Exception:  # noqa: BLE001 - 解析失败交由双模式兜底，不拦检索
        return None


def _resolve_kb_embedding_config(kb_id: int):
    """解析知识库实际使用的向量模型配置；没配任何模型时返回 None（settings 兜底）。"""
    from app.db.session import SessionLocal
    from app.services import ai_model_service
    from app.services.embedding_client import config_from_model

    with SessionLocal() as db:  # type: ignore[call-arg]
        record = ai_model_service.resolve_kb_embedding_model(db, kb_id)
        return config_from_model(record) if record is not None else None


def _check_kb(kb_id: int, tenant_id: Optional[int] = None) -> None:
    """校验知识库存在、未删除，**且属于调用方租户**。

    知识库是租户隔离资源 —— 主 RAG 路径的可见性规则
    （`permission_service.kb_read_conditions`）就是
    `tenant_id == 本租户 OR tenant_id IS NULL`。工作流这条路径原先只校验
    「存在且未删除」，于是租户 A 在 DSL 里填租户 B 的 kb_id 就能读到 B 的库
    全文；kb_id 是自增整数，可直接枚举（安全审计 F-005）。

    `tenant_id IS NULL` 的存量库放行，与主路径的兜底口径保持一致。
    调用方没有租户上下文时（单节点试跑）只校验存在性。

    报错刻意与「不存在」同款文案：不额外确认「这个 id 是有效的、只是不属于你」，
    避免把接口变成租户间知识库 id 的探测工具。
    """
    from app.db.session import SessionLocal
    from app.models.knowledge import KnowledgeBase

    with SessionLocal() as db:  # type: ignore[call-arg]
        kb = db.get(KnowledgeBase, kb_id)
        if kb is None or kb.is_deleted:
            raise ValueError(f"知识库 {kb_id} 不存在或已删除")
        kb_tenant = getattr(kb, "tenant_id", None)
        if tenant_id is not None and kb_tenant is not None and int(kb_tenant) != int(tenant_id):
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

        await asyncio.to_thread(_check_kb, kb_id, ctx.tenant_id)
        raw_hits = await asyncio.to_thread(_do_search, query, kb_id, top_k, ctx.tenant_id)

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
