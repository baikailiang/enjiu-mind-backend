"""对齐待复核队列的读写。

- **写入**发生在导入的图谱后置任务里（`ingestion.build_for_task`）：知识点与标准
  概念做向量对齐后，**所有没命中的**都进队列 —— 包括一个候选都没拿到的（那种
  「词库里根本没有」的情况恰恰最需要人看见，以前被静默丢掉了）；
- **读取**给复核界面用（`GET /kgraph/alignment/pending`）；
- **复核**：通过（关联已有概念）/ 驳回 / 晋升（新建全局概念），见文件末尾。

两侧都按租户过滤。写入是幂等的：同一任务重跑时先清掉它此前留下的 pending 记录，
否则重跑一次队列就多一份重复；但**已复核**（approved / rejected）的记录不动 ——
那是人工结论，不能被一次重跑抹掉。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Optional, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models.kg_alignment import (
    ALIGNMENT_STATUS_APPROVED,
    ALIGNMENT_STATUS_PENDING,
    ALIGNMENT_STATUS_REJECTED,
    ALIGNMENT_STATUSES,
    KgAlignmentCandidate,
)
from app.models.kg_ontology import PLATFORM_TENANT_ID
from app.services.knowledge_graph import ontology as kg_ontology
from app.services.knowledge_graph import ontology_store
from app.services.knowledge_graph.ontology import AlignmentResult
from app.services.knowledge_graph.store import GraphError

log = logging.getLogger(__name__)


class AlignmentReviewError(RuntimeError):
    """复核动作的领域错误：`status_code` 供接口层映射成 HTTP 状态码。"""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def enqueue_pending(
    db: Session,
    *,
    tenant_id: int,
    kb_id: int,
    task_id: str,
    alignments: Sequence[AlignmentResult],
) -> int:
    """把所有「未命中」的知识点写进待复核队列，返回写入条数。

    没命中的定义就是 `not matched`：拿到候选的等人挑，没拿到候选的同样要入队
    （`candidates=[]` + `degrade_reason`），否则「词库里没有这个概念」这件事
    永远没人看得到。
    """
    rows = [a for a in alignments if not a.matched]
    # 幂等：先清本任务此前的 pending（人工已复核的不动）
    db.execute(
        delete(KgAlignmentCandidate).where(
            KgAlignmentCandidate.task_id == task_id,
            KgAlignmentCandidate.status == ALIGNMENT_STATUS_PENDING,
        )
    )
    for item in rows:
        db.add(KgAlignmentCandidate(
            tenant_id=int(tenant_id),
            kb_id=int(kb_id),
            task_id=task_id,
            text=item.text,
            kp_node_id=(item.kp_node_id or "")[:255],
            candidates=json.dumps(item.candidates, ensure_ascii=False),
            degrade_reason=(item.degrade_reason or "未对齐到标准概念")[:255],
        ))
    db.commit()
    return len(rows)


def list_pending(
    db: Session,
    *,
    tenant_id: int,
    kb_ids: Sequence[int],
    status: str = ALIGNMENT_STATUS_PENDING,
    kb_id: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    """租户 + **可见知识库**维度的队列分页，返回 (items, total)。

    `kb_ids` 是调用方可见知识库的 id 集合（`permission_service.visible_kb_ids`），
    **必传**：这批候选带着 `kb_id`，只按租户过滤会让同租户任何人看到别人
    PRIVATE / 别人组织 SCOPE 的库里的知识点（列表接口 `/kgraph/alignment/pending`
    原先就是这样）。`kb_id` 是「再看某一个库」的额外筛选项，仍受 kb_ids 约束。
    """
    conditions = [KgAlignmentCandidate.tenant_id == int(tenant_id)]
    conditions.append(
        KgAlignmentCandidate.kb_id.in_([int(i) for i in kb_ids])
    )
    if status in ALIGNMENT_STATUSES:
        conditions.append(KgAlignmentCandidate.status == status)
    if kb_id is not None:
        conditions.append(KgAlignmentCandidate.kb_id == int(kb_id))

    total = db.scalar(
        select(func.count()).select_from(KgAlignmentCandidate).where(*conditions)
    ) or 0
    rows = db.scalars(
        select(KgAlignmentCandidate)
        .where(*conditions)
        .order_by(KgAlignmentCandidate.id.desc())
        .limit(max(1, min(int(limit), 200)))
        .offset(max(0, int(offset)))
    ).all()
    return ([_to_dict(row) for row in rows], int(total))


def _to_dict(row: KgAlignmentCandidate) -> dict[str, Any]:
    try:
        candidates = json.loads(row.candidates or "[]")
    except (TypeError, ValueError):
        candidates = []
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "kb_id": row.kb_id,
        "task_id": row.task_id,
        "text": row.text,
        "kp_node_id": row.kp_node_id,
        "candidates": candidates,
        "degrade_reason": row.degrade_reason,
        "status": row.status,
        "remark": row.remark,
        "resolved_concept_id": row.resolved_concept_id,
        "promoted": bool(row.promoted),
        "reviewer_id": row.reviewer_id,
        "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ── 复核动作（通过 / 驳回 / 晋升）────────────────────────────────────────


def _get_row(db: Session, candidate_id: int, *, tenant_id: int,
             kb_ids: Sequence[int]) -> KgAlignmentCandidate:
    """按 id 取一条，且必须落在「本租户 + 可见知识库」范围内。

    越权与不存在同样返回 404：不能靠状态码区分出「这条存在但不是你的」。
    """
    row = db.get(KgAlignmentCandidate, int(candidate_id))
    if (row is None or row.tenant_id != int(tenant_id)
            or row.kb_id not in {int(i) for i in kb_ids}):
        raise AlignmentReviewError("复核条目不存在", status_code=404)
    return row


def _ensure_pending(row: KgAlignmentCandidate) -> None:
    if row.status != ALIGNMENT_STATUS_PENDING:
        raise AlignmentReviewError("该条目已复核，不能重复操作", status_code=409)


def _kp_node_id(row: KgAlignmentCandidate) -> str:
    """知识点节点 id；历史行没存 kp_node_id 时按 ETL 的命名规则回推。"""
    return row.kp_node_id or f"kb{row.kb_id}:kp:{row.text}"


def _candidate_similarity(row: KgAlignmentCandidate, concept_id: str) -> float:
    """复核通过时沿用对齐阶段算出的相似度；人工填的候选没有就记 1.0。"""
    try:
        for item in json.loads(row.candidates or "[]"):
            if item.get("concept_id") == concept_id:
                return float(item.get("similarity") or 0.0)
    except (TypeError, ValueError):
        pass
    return 1.0


def _link_or_fail(row: KgAlignmentCandidate, concept_id: str, *,
                  tenant_id: int, similarity: float) -> None:
    kp_node_id = _kp_node_id(row)
    try:
        linked = kg_ontology.link_resolved_to(
            kp_node_id=kp_node_id, concept_id=concept_id,
            tenant_id=int(tenant_id), task_id=row.task_id,
            similarity=similarity)
    except GraphError as exc:
        raise AlignmentReviewError(
            f"图库写入失败：{exc}", status_code=503) from exc
    if not linked:
        raise AlignmentReviewError(
            f"知识点节点不存在（{kp_node_id}），可能已被重新导入或删除",
            status_code=409)


def _finish_review(db: Session, row: KgAlignmentCandidate, *,
                   status: str, concept_id: Optional[str], promoted: bool,
                   remark: str, reviewer_id: int) -> dict[str, Any]:
    row.status = status
    row.resolved_concept_id = concept_id
    row.promoted = promoted
    row.remark = (remark or "")[:255]
    row.reviewer_id = reviewer_id
    row.reviewed_at = datetime.now()
    db.commit()
    db.refresh(row)
    return _to_dict(row)


def review_candidate(db: Session, *, candidate_id: int, tenant_id: int,
                     kb_ids: Sequence[int], reviewer_id: int,
                     concept_id: str, remark: str = "") -> dict[str, Any]:
    """通过：把已有概念关联到这条知识点（补一条 RESOLVED_TO）。"""
    row = _get_row(db, candidate_id, tenant_id=tenant_id, kb_ids=kb_ids)
    _ensure_pending(row)
    concept_id = (concept_id or "").strip()
    if not concept_id:
        raise AlignmentReviewError("请选择一个标准概念")
    try:
        exists = kg_ontology.concept_exists(concept_id, tenant_id=tenant_id)
    except GraphError as exc:
        raise AlignmentReviewError(
            f"图库读取失败：{exc}", status_code=503) from exc
    if not exists:
        raise AlignmentReviewError("标准概念不存在", status_code=404)

    similarity = _candidate_similarity(row, concept_id)
    _link_or_fail(row, concept_id, tenant_id=tenant_id, similarity=similarity)
    return _finish_review(
        db, row, status=ALIGNMENT_STATUS_APPROVED, concept_id=concept_id,
        promoted=False, remark=remark, reviewer_id=reviewer_id)


def reject_candidate(db: Session, *, candidate_id: int, tenant_id: int,
                     kb_ids: Sequence[int], reviewer_id: int,
                     remark: str = "") -> dict[str, Any]:
    """驳回：只改队列状态，不动图谱。"""
    row = _get_row(db, candidate_id, tenant_id=tenant_id, kb_ids=kb_ids)
    _ensure_pending(row)
    return _finish_review(
        db, row, status=ALIGNMENT_STATUS_REJECTED, concept_id=None,
        promoted=False, remark=remark, reviewer_id=reviewer_id)


def promote_candidate(db: Session, *, candidate_id: int, tenant_id: int,
                      kb_ids: Sequence[int], reviewer_id: int,
                      name: str, category: str = "通用",
                      standard_id: Optional[str] = None,
                      remark: str = "") -> dict[str, Any]:
    """晋升：新建（或同名复用）一个全局标准概念，并关联到这条知识点。

    静态概念层全平台共享，所以这是平台级写操作（接口层限定超级管理员）。
    权威源在 DB（`kg_skill_concept`），写 DB 与图投影同一个事务语义；
    向量服务不可用时 `promote_concept` 会抛 503 —— 绝不落一个没有向量的概念。
    """
    row = _get_row(db, candidate_id, tenant_id=tenant_id, kb_ids=kb_ids)
    _ensure_pending(row)
    try:
        concept = ontology_store.promote_concept(
            db, name=name, category=category, standard_id=standard_id,
            tenant_id=PLATFORM_TENANT_ID, operator_id=reviewer_id)
    except GraphError as exc:
        raise AlignmentReviewError(
            f"图库写入失败：{exc}", status_code=503) from exc

    _link_or_fail(row, concept["concept_id"], tenant_id=tenant_id,
                  similarity=1.0)
    item = _finish_review(
        db, row, status=ALIGNMENT_STATUS_APPROVED,
        concept_id=concept["concept_id"], promoted=True, remark=remark,
        reviewer_id=reviewer_id)
    item["concept"] = concept
    return item
