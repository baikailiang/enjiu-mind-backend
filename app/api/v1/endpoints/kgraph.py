"""产教融合知识图谱：推理问答、本体管理与对齐复核接口。

本体权威源在 MySQL 词表（`kg_*`），图库静态层是发布投影：

- `POST /kgraph/reasoning/gap-analysis`：Graph-RAG 推理问答（学生/教师），
  证据链（防御性 OPTIONAL MATCH）+ Gap + LLM 四段式回答；LLM 缺失时降级
  返回纯规则结果，接口不失败；
- `POST /kgraph/ontology/seed`：导入平台词表并发布（超级管理员，幂等）；
- `POST /kgraph/ontology/import`：只导入 DB 词表、不发布（超级管理员）；
- `POST /kgraph/ontology/publish`：DB 词表投影到图库静态层（超级管理员）；
- `GET /kgraph/ontology/releases`：发布历史（超级管理员）；
- `GET /kgraph/ontology`：浏览当前租户可见的平台 + 本租户词表；
- `POST|PATCH|DELETE /kgraph/ontology/{kind}[/{code}]`：租户自定义词表 CRUD
  （只写 DB，发布后进图库）；
- `POST /kgraph/ontology/links/{kind}`、`DELETE /kgraph/ontology/links/{kind}/{left}/{right}`：
  租户关系行 CRUD；
- `GET /kgraph/alignment/pending`：对齐待复核队列；
- `POST /kgraph/alignment/{id}/approve|reject|promote`：通过 / 驳回 / 晋升；
- `GET /kgraph/health`：图存储驱动与降级状态 + 概念向量自检（`vector_check`，超级管理员）。
"""
from typing import Annotated, Any, NoReturn, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import (
    OrgAdminDep,
    PermissionDep,
    get_current_active_user,
    get_current_superuser,
    get_db,
)
from app.services import permission_service
from app.services.knowledge_graph import alignment_queue
from app.services.knowledge_graph import ontology as kg_ontology
from app.services.knowledge_graph import ontology_store
from app.services.knowledge_graph import reasoning as kg_reasoning
from app.services.knowledge_graph.ontology import OntologyActionError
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


class PublishRequest(BaseModel):
    force: bool = Field(default=False, description="重算全部概念 embedding")
    strict_vectors: bool = Field(
        default=True,
        description="向量未就绪时中止发布（首次播种可传 false 先投影结构）")
    tenant_id: Optional[int] = Field(
        default=None, ge=0,
        description="发布范围；仅超级管理员可指定 0（平台）或其他组织，"
                    "缺省为调用方当前组织")


class OntologyLinkRequest(BaseModel):
    """关系行请求：两端都是词条 code。"""

    left: str = Field(..., min_length=1, max_length=255,
                      description="左端 code（skill-role 为技能，concept-standard 为概念）")
    right: str = Field(..., min_length=1, max_length=255,
                       description="右端 code（skill-role 为岗位，concept-standard 为标准）")


class ApproveAlignmentRequest(BaseModel):
    concept_id: str = Field(..., min_length=1, max_length=255,
                            description="选中的标准概念 id（通常来自候选）")
    remark: str = Field(default="", max_length=255)


class RejectAlignmentRequest(BaseModel):
    remark: str = Field(default="", max_length=255)


class PromoteAlignmentRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80,
                      description="晋升后的标准概念名")
    category: str = Field(default="通用", max_length=64)
    standard_id: Optional[str] = Field(
        default=None, max_length=255,
        description="可选：让新概念 ALIGNS_WITH 某条标准")
    remark: str = Field(default="", max_length=255)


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


@router.post("/ontology/seed", summary="导入静态本体并发布到图库（管理员）")
def seed_ontology(
    body: SeedRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_superuser)],
) -> dict:
    """把 seed_data 的平台词表导入 DB（tenant_id=0），再投影到图库静态层。

    幂等；`force=true` 会用当前向量模型整体重算概念向量（换模型后必须做一次）。
    首次播种允许「结构先上、向量后补」，向量服务恢复后带 `force=true` 再跑一次。
    """
    try:
        return kg_ontology.seed_ontology(db, force=body.force)
    except OntologyActionError as exc:
        _raise_review_error(exc)


@router.post("/ontology/import", summary="仅导入平台词表到 DB（不发布，管理员）")
def import_ontology(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_superuser)],
) -> dict:
    """只写 DB 词表，不动图库；用于先编辑词表、再择机发布。"""
    return ontology_store.import_seed(db)


@router.post("/ontology/publish", summary="把 DB 词表投影到图库静态层（管理员）")
def publish_ontology(
    body: PublishRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> dict:
    """发布 = 平台词表（+ 本租户自定义词条）→ Neo4j 静态层。

    `strict_vectors=true`（默认）时，只要还有概念向量需要重算而向量服务不可用，
    发布直接失败并留下 failed 发布记录 —— 投影出去的对齐锚点没有向量等于坏数据。
    重复发布幂等（节点/关系 MERGE）。
    """
    try:
        return ontology_store.publish(
            db, tenant_id=_target_tenant(ctx, body.tenant_id),
            operator_id=ctx.user_id,
            force=body.force, strict_vectors=body.strict_vectors)
    except OntologyActionError as exc:
        _raise_review_error(exc)


@router.get("/ontology/releases", summary="本体发布历史（管理员）")
def list_ontology_releases(
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    limit: int = Query(default=20, ge=1, le=100),
    tenant_id: Optional[int] = Query(default=None, ge=0),
    exact: bool = Query(default=False, description="只返回该范围自己的发布"),
) -> dict:
    target = _target_tenant(ctx, tenant_id)
    return {
        "items": ontology_store.list_releases(
            db, tenant_id=target, limit=limit, exact=exact),
    }


@router.get("/ontology/status", summary="精确查询是否有未发布修改")
def ontology_status(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
    tenant_id: Optional[int] = Query(default=None, ge=0),
) -> dict:
    """对比当前词表与最近一次成功发布，返回 dirty 与增删改明细。

    普通用户只能查本组织；平台超管可传 0 查平台，或指定组织。
    """
    return ontology_store.ontology_status(
        db, tenant_id=_target_tenant(ctx, tenant_id))


@router.get("/ontology", summary="浏览静态本体（标准/岗位/技能/概念）")
def browse_ontology(
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_active_user)],
    ctx: PermissionDep,
    tenant_id: Optional[int] = Query(default=None, ge=0),
) -> dict:
    """当前范围可见的平台词表 + 指定组织自定义词条（DB 权威源）。"""
    return ontology_store.browse(db, tenant_id=_target_tenant(ctx, tenant_id))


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
    """知识点没能对齐到标准概念的都进这里等人工复核（包括没有候选的）。

    以前这些候选只活在内存里，任务一删就没了 —— 于是「差一点就能对上」的知识点
    永远没人看得到，图谱的 `aligned` 计数也长期偏低；而一个候选都没有的情况
    （词库里根本没有这个概念）更是完全静默。现在它们落在
    `kg_alignment_candidates` 表里，按租户隔离、独立于任务存活，
    并带上 `degrade_reason` 说明为什么没对齐上。

    复核动作见同组的 `approve` / `reject` / `promote`。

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


def _raise_review_error(exc: Exception) -> NoReturn:
    status_code = getattr(exc, "status_code", 400)
    raise HTTPException(status_code=status_code, detail=str(exc)) from exc


def _target_tenant(ctx: Any, requested: Optional[int]) -> int:
    """解析本次操作的范围：组织管理员只能操作本组织，超管可指定平台/任意组织。"""
    current = int(ctx.tenant_id)
    if requested is None:
        return current
    target = int(requested)
    if target == current:
        return target
    if ctx.is_superuser:
        return target
    raise HTTPException(
        status_code=403,
        detail="只能管理本组织的词条；跨组织操作需要平台超级管理员权限",
    )


@router.post("/ontology/links/{kind}", summary="新增租户词表关系（组织管理员）")
def create_ontology_link(
    kind: str,
    body: OntologyLinkRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    tenant_id: Optional[int] = Query(default=None, ge=0),
) -> dict:
    """新增一条关系行（`skill-role` / `concept-standard` / `skill-concept`）。

    两端必须在「平台 ∪ 目标组织」可见范围内；平台关系只有超管能写。
    只写 DB，图库静态层要等发布才更新。
    """
    try:
        return ontology_store.create_link(
            db, kind=kind, tenant_id=_target_tenant(ctx, tenant_id),
            left=body.left, right=body.right)
    except OntologyActionError as exc:
        _raise_review_error(exc)


@router.delete("/ontology/links/{kind}/{left}/{right}",
               summary="删除租户词表关系（组织管理员）")
def delete_ontology_link(
    kind: str,
    left: str,
    right: str,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    tenant_id: Optional[int] = Query(default=None, ge=0),
) -> dict:
    try:
        return ontology_store.delete_link(
            db, kind=kind, tenant_id=_target_tenant(ctx, tenant_id),
            left=left, right=right)
    except OntologyActionError as exc:
        _raise_review_error(exc)


@router.post("/ontology/{kind}", summary="新增租户词条（组织管理员）")
def create_ontology_entry(
    kind: str,
    body: dict[str, Any],
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    tenant_id: Optional[int] = Query(default=None, ge=0),
) -> dict:
    """新增一条词条（`standards` / `job-roles` / `skills` / `concepts` /
    `major-categories`）。组织管理员固定写本组织；超管可传 0 写平台。"""
    try:
        return ontology_store.create_entry(
            db, kind=kind, tenant_id=_target_tenant(ctx, tenant_id), data=body)
    except OntologyActionError as exc:
        _raise_review_error(exc)


@router.patch("/ontology/{kind}/{code}", summary="更新租户词条（组织管理员）")
def update_ontology_entry(
    kind: str,
    code: str,
    body: dict[str, Any],
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    tenant_id: Optional[int] = Query(default=None, ge=0),
) -> dict:
    """更新指定范围的词条；`code` 与 `tenant_id` 不可改。"""
    try:
        return ontology_store.update_entry(
            db, kind=kind, tenant_id=_target_tenant(ctx, tenant_id),
            code=code, data=body)
    except OntologyActionError as exc:
        _raise_review_error(exc)


@router.delete("/ontology/{kind}/{code}", summary="删除租户词条（组织管理员）")
def delete_ontology_entry(
    kind: str,
    code: str,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
    tenant_id: Optional[int] = Query(default=None, ge=0),
) -> dict:
    """删除指定范围的词条并清理同范围下指向它的关系行。

    组织管理员只能删本组织；平台词条仅超管可删。图库节点/关系由下一次发布
    按差集 prune 掉。
    """
    try:
        return ontology_store.delete_entry(
            db, kind=kind, tenant_id=_target_tenant(ctx, tenant_id), code=code)
    except OntologyActionError as exc:
        _raise_review_error(exc)


@router.post("/alignment/{candidate_id}/approve", summary="复核通过：关联已有标准概念")
def approve_alignment(
    candidate_id: int,
    body: ApproveAlignmentRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> dict:
    """把这条知识点关联到选中的标准概念（补一条 `RESOLVED_TO`）。

    只动当前租户自己的知识点与关系，不改静态概念层；知识点节点已不存在时
    返回 409（图谱可能被重新导入过），不是静默成功。
    """
    try:
        return alignment_queue.review_candidate(
            db, candidate_id=candidate_id, tenant_id=ctx.tenant_id,
            kb_ids=permission_service.visible_kb_ids(db, ctx),
            reviewer_id=ctx.user_id, concept_id=body.concept_id,
            remark=body.remark)
    except (alignment_queue.AlignmentReviewError, OntologyActionError) as exc:
        _raise_review_error(exc)


@router.post("/alignment/{candidate_id}/reject", summary="复核驳回")
def reject_alignment(
    candidate_id: int,
    body: RejectAlignmentRequest,
    db: Annotated[Session, Depends(get_db)],
    ctx: OrgAdminDep,
) -> dict:
    """驳回：只改队列状态，不动图谱。已复核过的条目返回 409。"""
    try:
        return alignment_queue.reject_candidate(
            db, candidate_id=candidate_id, tenant_id=ctx.tenant_id,
            kb_ids=permission_service.visible_kb_ids(db, ctx),
            reviewer_id=ctx.user_id, remark=body.remark)
    except (alignment_queue.AlignmentReviewError, OntologyActionError) as exc:
        _raise_review_error(exc)


@router.post("/alignment/{candidate_id}/promote",
             summary="复核晋升：新建全局标准概念并关联（超级管理员）")
def promote_alignment(
    candidate_id: int,
    body: PromoteAlignmentRequest,
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[Any, Depends(get_current_superuser)],
    ctx: PermissionDep,
) -> dict:
    """把一条「标准里没有」的知识点晋升成全局标准概念，再关联到该知识点。

    **限定超级管理员**：静态概念层全平台共享，普通组织管理员晋升等于把自己的
    课程词汇写进所有租户的本体，必须走平台级审核。向量服务不可用时返回 503，
    绝不落一个没有 embedding、永远无法参与后续对齐的概念。
    """
    try:
        return alignment_queue.promote_candidate(
            db, candidate_id=candidate_id, tenant_id=ctx.tenant_id,
            kb_ids=permission_service.visible_kb_ids(db, ctx),
            reviewer_id=ctx.user_id, name=body.name,
            category=body.category, standard_id=body.standard_id,
            remark=body.remark)
    except (alignment_queue.AlignmentReviewError, OntologyActionError) as exc:
        _raise_review_error(exc)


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
