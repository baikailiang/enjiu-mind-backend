"""全局宏观洞察图谱引擎接口（独立路由 /api/v1/global-kgraph/*）。

- `POST /global-kgraph/build`：全量冷启动（聚类拟合 + 簇摘要 + 层次社区）；
- `POST /global-kgraph/ingest`：增量分流（>=0.85 归簇 / <0.85 新簇预警）；
- `POST /global-kgraph/reasoning/macro-analysis`：全校宏观战略问答（Map-Reduce）；
- `GET /global-kgraph/status` / `communities` / `alerts`：运维与浏览。

与微观 /kgraph/* 完全隔离；全部接口按当前用户租户过滤数据。
"""
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import PermissionDep, get_current_active_user, get_db
from app.services.global_graph import pipeline, reasoning, summarizer
from app.services.global_graph.store import GlobalGraphError, get_global_store

router = APIRouter(prefix="/global-kgraph", tags=["全局宏观图谱"])


class BuildRequest(BaseModel):
    """冷启动构建请求。texts 为空时从语料源（当前为空集）自动收敛并报错提示。"""

    texts: list[str] = Field(default_factory=list, max_length=50000,
                             description="参与聚类的文本切片（教学大纲/教案等）")
    embeddings: Optional[list[list[float]]] = Field(
        default=None,
        description="与 texts 对齐的向量（缺省时调用向量服务在线生成）")


class IngestRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=200,
                             description="新增文本切片（行业标准/招聘技术清单/新版培养方案）")
    source_name: str = Field(default="", max_length=200,
                             description="来源说明（进预警摘要）")


class MacroAnalysisRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    top_communities: Optional[int] = Field(default=None, ge=1, le=30,
                                           description="Map 阶段加载的报告数上限")


def _embed_or_fail(texts: list[str]) -> list[list[float]]:
    """在线补向量：宏观图谱是全局共享的（没有知识库上下文），固定用本地 bge-m3。"""
    return pipeline.embed_texts(texts)


@router.post("/build", summary="全量冷启动构建（聚类+摘要+层次社区）")
def build_graph(
    body: BuildRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict:
    """模块 1+2：流式聚类（partial_fit）-> 簇归档 -> LLM 摘要 -> 层次社区。

    幂等：重复构建复用哈希登记，内容未变的簇跳过 LLM（Token 只花在变化上）。
    """
    texts = pipeline.denoise_chunks(body.texts)
    if len(texts) < 10:
        raise HTTPException(
            status_code=400,
            detail=f"去噪后有效切片不足（{len(texts)} 条 < 10），无法聚类")
    vectors = body.embeddings if body.embeddings else _embed_or_fail(texts)
    if len(vectors) != len(texts):
        raise HTTPException(status_code=400, detail="向量与文本数量不一致")

    fit = pipeline.fit_streaming(vectors, tenant_id=ctx.tenant_id)
    buckets = pipeline.archive_clusters(
        ctx.tenant_id, texts, _labels_for(fit, vectors))
    summary = summarizer.summarize_clusters(db, tenant_id=ctx.tenant_id,
                                            buckets=buckets)
    hierarchy = summarizer.build_community_hierarchy(
        db, tenant_id=ctx.tenant_id, centroids=fit["centroids"])
    return {
        "tenant_id": ctx.tenant_id,
        "clusters": fit["k"],
        "effective_chunks": len(texts),
        "batches": fit["batches"],
        "summary": summary,
        "hierarchy": hierarchy,
        "store": get_global_store().driver_name,
    }


def _labels_for(fit: dict, vectors) -> Any:
    import numpy as np

    labels, _ = pipeline.assign_clusters(vectors, fit["centroids"])
    return labels


@router.post("/ingest", summary="增量分流与新型技能脱节预警")
def ingest_texts(
    body: IngestRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict:
    """模块 3：>= 0.85 归入既有簇（异步摘要重写）；
    < 0.85 开新簇并打 uncovered_industry_skill 预警。"""
    texts = [t.strip() for t in body.texts if t.strip()]
    if not texts:
        raise HTTPException(status_code=400, detail="没有有效文本")
    vectors = _embed_or_fail(texts)
    try:
        return summarizer.route_new_texts(
            db, tenant_id=ctx.tenant_id, texts=texts, vectors=vectors,
            source_name=body.source_name)
    except GlobalGraphError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/reasoning/macro-analysis", summary="全局宏观战略分析问答")
async def macro_analysis(
    body: MacroAnalysisRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict:
    """模块 4：Map（并行加载社区报告/预警簇）-> Reduce（LLM 战略诊断）。"""
    return await reasoning.macro_analysis(
        db, tenant_id=ctx.tenant_id, question=body.question,
        top_communities=body.top_communities)


@router.get("/status", summary="工作区与图库状态")
def global_status(
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict:
    return reasoning.build_status(ctx.tenant_id)


@router.get("/communities", summary="层次社区报告浏览")
def list_communities(
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
    level: Optional[int] = None,
    keyword: str = "",
    limit: int = 50,
) -> dict:
    store = get_global_store()
    return {"items": store.list_reports(
        tenant_id=ctx.tenant_id, level=level, keyword=keyword.strip(),
        limit=min(limit, 200))}


@router.get("/alerts", summary="新型技能脱节预警清单")
def list_alerts(
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict:
    store = get_global_store()
    return {"items": store.list_alerts(tenant_id=ctx.tenant_id)}
