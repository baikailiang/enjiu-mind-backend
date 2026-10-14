"""对齐待复核队列的读写。

- **写入**发生在导入的图谱后置任务里（`ingestion.build_for_task`）：知识点与标准
  概念做向量对齐后，**没命中但拿到了候选**的那些进队列，不再直接丢弃；
- **读取**给复核界面用（`GET /kgraph/alignment/pending`）。

两侧都按租户过滤。写入是幂等的：同一任务重跑时先清掉它此前留下的 pending 记录，
否则重跑一次队列就多一份重复；但**已复核**（approved / rejected）的记录不动 ——
那是人工结论，不能被一次重跑抹掉。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models.kg_alignment import (
    ALIGNMENT_STATUS_PENDING,
    ALIGNMENT_STATUSES,
    KgAlignmentCandidate,
)
from app.services.knowledge_graph.ontology import AlignmentResult

log = logging.getLogger(__name__)


def enqueue_pending(
    db: Session,
    *,
    tenant_id: int,
    kb_id: int,
    task_id: str,
    alignments: Sequence[AlignmentResult],
) -> int:
    """把「未命中但有候选」的知识点写进待复核队列，返回写入条数。"""
    rows = [a for a in alignments if not a.matched and a.candidates]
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
            candidates=json.dumps(item.candidates, ensure_ascii=False),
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
        "candidates": candidates,
        "status": row.status,
        "remark": row.remark,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
