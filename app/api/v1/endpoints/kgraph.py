"""产教融合知识图谱：推理问答与本体管理接口。

- `POST /kgraph/reasoning/gap-analysis`：Graph-RAG 推理问答（学生/教师），
  证据链（防御性 OPTIONAL MATCH）+ Gap + LLM 四段式回答；LLM 缺失时降级
  返回纯规则结果，接口不失败；
- `POST /kgraph/ontology/seed`：导入真实标准静态本体（超级管理员，幂等）；
- `GET /kgraph/ontology`：浏览静态层（标准/岗位/技能/概念）；
- `GET /kgraph/health`：图存储驱动与降级状态。
"""
from typing import Annotated, Any, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    PermissionDep,
    get_current_active_user,
    get_current_superuser,
    get_db,
)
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
    """
    return await kg_reasoning.gap_analysis(
        db,
        tenant_id=ctx.tenant_id,
        question=body.question,
        course_names=[name.strip() for name in body.course_names if name.strip()],
        target_job_role=body.target_job_role,
        student_no=body.student_no.strip(),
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


@router.get("/health", summary="图存储驱动与健康状态")
def kgraph_health(
    _: Annotated[Any, Depends(get_current_active_user)],
) -> dict:
    return graph_status()
