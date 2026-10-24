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

from app.core.workflow_engine.errors import (
    ClassifiedError,
    ErrorCode,
    KnowledgeBaseUnavailable,
)
from app.core.workflow_engine.executors.base import (
    NodeExecutionContext,
    NodeExecutionResult,
    NodeExecutor,
)

_DEFAULT_TOP_K = 5
_MAX_TOP_K = 20
_DEFAULT_MAX_CHARS = 10000


def _resolve_caller_ctx(db, user_id: Optional[int]):
    """在已有会话里解析**调用方**的钥匙包；没有身份时返回 None。"""
    if user_id is None:
        return None
    from app.models.user import User
    from app.services import permission_service

    user = db.get(User, int(user_id))
    if user is None:
        return None
    return permission_service.resolve_permission_context(db, user)


def _require_caller_ctx(user_id: Optional[int]):
    """取调用方钥匙包；拿不到就**拒绝检索**（fail-closed）。

    拿不到身份时唯一还能拼出来的过滤条件是「租户」，而租户级过滤挡不住同租户
    的越权（见 `_check_kb` 的说明）。与其静默放宽成租户级，不如让这次检索失败。
    """
    from app.db.session import SessionLocal

    with SessionLocal() as db:  # type: ignore[call-arg]
        ctx = _resolve_caller_ctx(db, user_id)
    if ctx is None:
        raise ClassifiedError(
            ErrorCode.KNOWLEDGE_ACCESS_DENIED,
            f"知识库检索节点缺少调用方身份，无法按可见范围过滤，拒绝检索"
            f"（user_id={user_id!r}）",
            suggestion=(
                "检索结果必须按调用方可见范围过滤（PRIVATE 仅所有者、SCOPE 需组织钥匙）。"
                "请在带登录态的工作流运行入口执行；程序化调用需显式传入 user_id。"
            ),
            detail={"user_id": user_id},
        )
    return ctx


def _do_search(
    query: str, kb_id: int, top_k: int, user_id: Optional[int] = None
) -> list[dict[str, Any]]:
    """实际检索（可注入替换以便测试）。haystack 未安装时抛出可分类错误。

    查询向量用该知识库实际使用的向量模型（显式配置优先，其次模型中心默认，
    都没有时传 None 走 settings 环境配置）：查询向量和库里的向量必须同源，
    知识库选了非默认维度的模型时，检索也随之路由到对应维度的集合。

    **权限过滤用调用方的钥匙包**（`permission_service.milvus_prefilter`），与主
    RAG 路径逐字同口径：`tenant_id == 调用方租户 AND (公开 OR 组织范围内 OR 本人)`。
    以前这里只拼 `tenant_id == 调用方租户` —— 同租户的人因此能在这个节点里检索到
    别人 PRIVATE / 别的组织 SCOPE 的文档。
    """
    try:
        from app.haystack.pipelines import search as haystack_search
    except ImportError as exc:
        raise RuntimeError(
            "向量检索组件不可用（haystack/milvus 未安装或配置缺失），无法执行知识库检索"
        ) from exc
    embedding_config = _resolve_kb_embedding_config(kb_id)
    permission = _require_caller_ctx(user_id).milvus_prefilter()
    return haystack_search(
        query, top_k=top_k, kb_id=kb_id, embedding_config=embedding_config,
        permission=permission,
    )


def _resolve_kb_embedding_config(kb_id: int):
    """解析知识库实际使用的向量模型配置；没配任何模型时返回 None（settings 兜底）。"""
    from app.db.session import SessionLocal
    from app.services import ai_model_service
    from app.services.embedding_client import config_from_model

    with SessionLocal() as db:  # type: ignore[call-arg]
        record = ai_model_service.resolve_kb_embedding_model(db, kb_id)
        return config_from_model(record) if record is not None else None


def _check_kb(
    kb_id: int, tenant_id: Optional[int] = None, user_id: Optional[int] = None
) -> None:
    """校验知识库存在、未删除，**且调用方确实有权访问它**。

    两重判定，与主 RAG 路径（`knowledge` 端点的 `_kb_or_404`）一致：
    1. **归属**：kb 属于调用方租户。知识库是租户隔离资源，主路径的可见性规则
       （`permission_service.kb_read_conditions`）就是
       `tenant_id == 本租户 OR tenant_id IS NULL`。工作流这条路径原先只校验
       「存在且未删除」，于是租户 A 在 DSL 里填租户 B 的 kb_id 就能读到 B 的库
       全文；kb_id 是自增整数，可直接枚举（安全审计 F-005）。
    2. **可见性**：调用方钥匙包能读到这个 kb（`can_read_row`）—— 公开库人人可读、
       SCOPE 库要组织钥匙、PRIVATE 库只有所有者。**这一条原先整个缺失**：只挡住
       了跨租户，同租户的人填一个自己看不到的 kb_id 照样能检索它的全文，而
       「看不到」正是 PRIVATE / 别人组织 SCOPE 的库。拿不到调用方钥匙包时
       **不放行**（同租户 ≠ 可读）。

    `tenant_id IS NULL` 的存量库放行，与主路径的兜底口径保持一致。

    报错刻意与「不存在」同款文案：不额外确认「这个 id 是有效的、只是不属于你」，
    避免把接口变成租户间知识库 id 的探测工具。
    """
    from app.db.session import SessionLocal
    from app.models.knowledge import KnowledgeBase

    with SessionLocal() as db:  # type: ignore[call-arg]
        kb = db.get(KnowledgeBase, kb_id)
        if kb is None or kb.is_deleted:
            raise KnowledgeBaseUnavailable(f"知识库 {kb_id} 不存在或已删除")
        kb_tenant = getattr(kb, "tenant_id", None)
        if tenant_id is not None and kb_tenant is not None and int(kb_tenant) != int(tenant_id):
            raise KnowledgeBaseUnavailable(f"知识库 {kb_id} 不存在或已删除")
        ctx = _resolve_caller_ctx(db, user_id)
        if ctx is None or not ctx.can_read_row(
            tenant_id=kb_tenant,
            visibility=getattr(kb, "visibility", None),
            scope_id=getattr(kb, "scope_id", None),
            owner_id=getattr(kb, "owner_id", None),
        ):
            raise KnowledgeBaseUnavailable(f"知识库 {kb_id} 不存在或已删除")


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
            raw = config.get("kb_id")
            raise ClassifiedError(
                ErrorCode.KNOWLEDGE_CONFIG_INVALID,
                (
                    f"知识库检索节点 {ctx.node.id} 未选择知识库"
                    if raw in (None, "")
                    else f"知识库检索节点 {ctx.node.id} 的 kb_id 非法：{raw!r}"
                ),
                suggestion="双击该节点，在「知识库」下拉里选择一个库（kb_id 必须是正整数）。",
                detail={"node_id": ctx.node.id, "kb_id": raw},
            ) from exc
        if kb_id <= 0:
            raise ClassifiedError(
                ErrorCode.KNOWLEDGE_CONFIG_INVALID,
                f"知识库检索节点 {ctx.node.id} 的 kb_id 非法：{kb_id}",
                suggestion="双击该节点，在「知识库」下拉里选择一个库（kb_id 必须是正整数）。",
                detail={"node_id": ctx.node.id, "kb_id": kb_id},
            )
        query = str(config.get("query") or "").strip()
        if not query:
            raise ClassifiedError(
                ErrorCode.RETRIEVAL_QUERY_EMPTY,
                f"知识库检索节点 {ctx.node.id} 的检索语句为空",
                suggestion=(
                    "双击该节点填写检索语句（可直接引用上游变量，如 {{#start_1.query#}}）；"
                    "若已引用变量，检查上游是否输出了空值或被条件分支跳过。"
                ),
                detail={"node_id": ctx.node.id},
            )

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

        await asyncio.to_thread(_check_kb, kb_id, ctx.tenant_id, ctx.user_id)
        raw_hits = await asyncio.to_thread(_do_search, query, kb_id, top_k, ctx.user_id)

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
