"""产教融合知识图谱：推理问答与本体管理接口。

- `POST /kgraph/reasoning/gap-analysis`：Graph-RAG 推理问答（学生/教师），
  证据链（防御性 OPTIONAL MATCH）+ Gap + LLM 四段式回答；LLM 缺失时降级
  返回纯规则结果，接口不失败；
- `POST /kgraph/ontology/seed`：导入真实标准静态本体（超级管理员，幂等）；
- `GET /kgraph/ontology`：浏览静态层（标准/岗位/技能/概念）；
- `GET /kgraph/health`：图存储驱动与降级状态 + 概念向量自检（`vector_check`，超级管理员）。
"""
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    PermissionDep,
    get_current_active_user,
    get_current_superuser,
    get_db,
)
from app.services import permission_service
from app.services.knowledge_graph import alignment_queue
from app.services.knowledge_graph import ontology as kg_ontology
from app.services.knowledge_graph import reasoning as kg_reasoning
from app.services.knowledge_graph.store import graph_status

router = APIRouter(prefix="/kgraph", tags=["知识图谱"])


class GapAnalysisRequest(BaseModel):
    """推理问答请求。"""

    question: str = Field(..., min_length=1, max_length=1000,
                          description="自然语言问题，如：我学了 Java 程序设计，想面 Java 后端开发，还差什么技能？")
    course_names: list[str] = Field(default_factory=list, max_length=30,
                                    description="学生已修/在读课程名列表")
    target_job_role: str = Field(..., min_length=1, max_length=64,
                                 description="目标岗位（将按名称模糊匹配 JobRole）")
    student_no: str = Field(default="", max_length=64,
                            description="学号（可选，取学生基线画像）")


class SeedRequest(BaseModel):
    force: bool = Field(default=False, description="重算概念 embedding")


@router.post("/reasoning/gap-analysis", summary="Graph-RAG 技能差距推理问答")
async def gap_analysis(
    body: GapAnalysisRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict:
    """端到端推理：证据链（学生基线+课程覆盖+实训工具+岗位标准技能）→
    Gap 计算 → LLM 四段式回答（基线肯定/差距推导/工具脱节/弥补方案）。

    防御性：证据链全程 OPTIONAL MATCH，缺实训/缺对齐不断链；LLM 不可用时
    降级返回规则结果（degraded=true），接口永不 500。

    **可见范围**：知识图谱没有 visibility 属性，只能按节点 id 里的来源库剪
    （`kb{kb_id}:...`）。所以这里先取「当前用户可见的知识库」再下传 —— 否则
    同租户任何人报一个课程名就能读到别人 PRIVATE / 别人组织 SCOPE 的库内容
    （岗位标准这类静态本体是全平台共享的，不受影响）。
    """
    return await kg_reasoning.gap_analysis(
        db,
        tenant_id=ctx.tenant_id,
        question=body.question,
        course_names=[name.strip() for name in body.course_names if name.strip()],
        target_job_role=body.target_job_role,
        student_no=body.student_no.strip(),
        kb_ids=permission_service.visible_kb_ids(db, ctx),
    )


@router.post("/ontology/seed", summary="导入静态本体（真实标准，管理员）")
def seed_ontology(
    body: SeedRequest,
    _: Annotated[Any, Depends(get_current_superuser)],
    ctx: PermissionDep,
) -> dict:
    """导入 seed_data 中的真实权威标准（人社部 / 教育部 1+X）。幂等。"""
    return kg_ontology.seed_ontology(tenant_id=ctx.tenant_id, force=body.force)


@router.get("/ontology", summary="浏览静态本体（标准/岗位/技能/概念）")
def browse_ontology(
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
) -> dict:
    concepts = kg_ontology.load_concept_embeddings(ctx.tenant_id)
    return {
        "standards": [c for c in kg_ontology.seed_data.STANDARDS],
        "job_roles": [c for c in kg_ontology.seed_data.JOB_ROLES],
        "required_skills": [c for c in kg_ontology.seed_data.REQUIRED_SKILLS],
        "concepts": [
            {"id": c["id"], "name": c["name"], "category": c.get("category")}
            for c in concepts
        ],
    }


@router.get("/alignment/pending", summary="对齐待复核队列（未命中的知识点）")
def list_pending_alignments(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
    status: str = Query(default="pending",
                        description="pending / approved / rejected"),
    kb_id: Optional[int] = Query(default=None, description="只看某个知识库"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """知识点没能对齐到标准概念、但拿到了候选的，进这里等人工复核。

    以前这些候选只活在内存里，任务一删就没了 —— 于是「差一点就能对上」的知识点
    永远没人看得到，图谱的 `aligned` 计数也长期偏低。现在它们落在
    `kg_alignment_candidates` 表里，按租户隔离、独立于任务存活。

    复核动作（把某条候选确认成 RESOLVED_TO / 驳回）还没做：那需要产品先定
    「确认后是否真的补一条对标边、多个候选时算哪个」，这里只保证候选不丢、可查。

    **可见范围**：候选带着 `kb_id`，只按租户过滤会让同租户任何人看到别人
    PRIVATE / 别人组织 SCOPE 的库里的知识点，所以额外按「当前用户可见的知识库」
    收窄。
    """
    items, total = alignment_queue.list_pending(
        db, tenant_id=ctx.tenant_id, kb_ids=permission_service.visible_kb_ids(db, ctx),
        status=status, kb_id=kb_id,
        limit=limit, offset=offset)
    return {"items": items, "total": total, "status": status,
            "limit": limit, "offset": offset}


@router.get("/health", summary="图存储驱动与健康状态（含概念向量自检，仅超级管理员）")
def kgraph_health(
    _: Annotated[Any, Depends(get_current_superuser)],
    refresh: bool = Query(default=False,
                          description="跳过缓存，强制重跑概念向量自检"),
) -> dict:
    """图存储状态 + **概念向量自检**（平台级，仅超级管理员）。

    权限与同页的 `POST /kgraph/ontology/seed` 保持同一口径：概念向量是**全平台
    共享**的静态本体层，这张卡只出现在「设置 → 平台运营」，本接口因此也只对平台
    超级管理员开放，避免前端隐藏入口、后端却能任意登录用户读取。

    `vector_check` 这一段是只读体检：抽几个概念，比对「图里存的向量」与「用当前
    向量服务现算的向量」的余弦。要防的是「换了本地向量模型 / 改了
    `LOCAL_EMBEDDING_API_BASE` 之后静默失效」—— 那种情况下维度仍是 1024、
    接口全 200，只是相似度变成噪声、对齐命中率暴跌，**没有任何地方会报错**，
    只能靠主动体检看见（见 ontology.concept_vector_health）。

    体检只读、失败降级（`status: unavailable`），绝不让健康检查本身失败；
    结果缓存 5 分钟（异常态 1 分钟），`refresh=true` 可强制重跑。
    """
    status = graph_status()
    if status.get("ok"):
        status["vector_check"] = kg_ontology.concept_vector_health(refresh=refresh)
    else:
        # 图库都不通，体检没有意义（而且它自己也会去读图库，白等一轮）
        status["vector_check"] = {
            "status": "unavailable",
            "detail": "图存储不可用，跳过概念向量自检",
        }
    return status
