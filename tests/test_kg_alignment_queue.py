"""对齐待复核队列（`kg_alignment_candidates`）的读写。

背景：知识点与标准概念做向量对齐时，低于阈值的候选以前**直接丢弃** ——
`AlignmentResult.candidates` 只在内存里活一次，随任务删除一起消失。
现在它们落库成有状态的队列，这个文件守住四条：

1. 只有「未命中**且有候选**」的才入队（命中了的、连候选都没有的都不该进来）；
2. 按租户隔离（甲租户的候选乙租户读不到）；
3. 同一任务重跑幂等（不会堆重复）；
4. 人工已复核的记录不被重跑抹掉。
"""
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.kg_alignment import (
    ALIGNMENT_STATUS_APPROVED,
    KgAlignmentCandidate,
)
from app.services.knowledge_graph import alignment_queue
from app.services.knowledge_graph.ontology import AlignmentResult

TENANT_A = 1
TENANT_B = 2
KB_ID = 7
TASK_ID = "t-align"


def _session() -> Session:
    engine = create_engine("sqlite://")
    KgAlignmentCandidate.__table__.create(engine)
    return Session(engine)


def _alignments() -> list[AlignmentResult]:
    return [
        # 未命中 + 有候选 -> 入队
        AlignmentResult(text="Spring全家桶快速上手", matched=False, candidates=[
            {"concept_id": "concept-springboot", "concept_name": "SpringBoot框架开发",
             "similarity": 0.62},
        ]),
        # 已命中 -> 不入队
        AlignmentResult(text="面向对象编程", matched=True,
                        concept_id="concept-oop", similarity=0.91),
        # 未命中但连候选都没有 -> 不入队（没什么可复核的）
        AlignmentResult(text="与技能无关的一句套话", matched=False),
    ]


def test_only_unmatched_with_candidates_is_enqueued():
    with _session() as db:
        saved = alignment_queue.enqueue_pending(
            db, tenant_id=TENANT_A, kb_id=KB_ID, task_id=TASK_ID,
            alignments=_alignments())
        assert saved == 1

        items, total = alignment_queue.list_pending(db, tenant_id=TENANT_A, kb_ids=[KB_ID])
        assert total == 1
        assert items[0]["text"] == "Spring全家桶快速上手"
        assert items[0]["status"] == "pending"
        assert items[0]["kb_id"] == KB_ID
        # 候选要能原样读回来（复核时靠它挑概念）
        assert items[0]["candidates"][0]["concept_name"] == "SpringBoot框架开发"
        assert items[0]["candidates"][0]["similarity"] == 0.62


def test_queue_is_tenant_scoped():
    with _session() as db:
        alignment_queue.enqueue_pending(
            db, tenant_id=TENANT_A, kb_id=KB_ID, task_id=TASK_ID,
            alignments=_alignments())
        _, mine = alignment_queue.list_pending(db, tenant_id=TENANT_A, kb_ids=[KB_ID])
        other, theirs = alignment_queue.list_pending(
            db, tenant_id=TENANT_B, kb_ids=[KB_ID])
        assert mine == 1
        assert theirs == 0 and other == []


def test_rerun_is_idempotent_but_keeps_reviewed_rows():
    """同一任务重跑不堆重复；人工已复核的那条不能被重跑清掉。"""
    with _session() as db:
        alignment_queue.enqueue_pending(
            db, tenant_id=TENANT_A, kb_id=KB_ID, task_id=TASK_ID,
            alignments=_alignments())
        # 人工复核掉这一条
        row = db.query(KgAlignmentCandidate).one()
        row.status = ALIGNMENT_STATUS_APPROVED
        db.commit()

        alignment_queue.enqueue_pending(
            db, tenant_id=TENANT_A, kb_id=KB_ID, task_id=TASK_ID,
            alignments=_alignments())

        # 待复核仍只有 1 条（重跑写的那条），已复核的那条还在
        _, pending_total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[KB_ID])
        assert pending_total == 1
        assert db.query(KgAlignmentCandidate).count() == 2
        reviewed, reviewed_total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[KB_ID],
            status=ALIGNMENT_STATUS_APPROVED)
        assert reviewed_total == 1 and reviewed[0]["status"] == ALIGNMENT_STATUS_APPROVED


def test_list_pending_filters_by_visible_kb_ids():
    """**可见知识库之外的一条都不返回**（本次修复的核心）。

    候选带着 kb_id，只按租户过滤的话同租户任何人都会看到别人 PRIVATE /
    别人组织 SCOPE 的库里的知识点 —— 而「看不到那个库」恰恰是这两种库的常态。
    """
    with _session() as db:
        alignment_queue.enqueue_pending(
            db, tenant_id=TENANT_A, kb_id=KB_ID, task_id=TASK_ID,
            alignments=_alignments())
        # 同一个租户、同一条候选：可见集合里没有这个库 → 读不到
        items, total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[])
        assert (items, total) == ([], 0)
        items, total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[KB_ID + 1])
        assert (items, total) == ([], 0)
        # 在可见集合里 → 照常读到
        items, total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[KB_ID])
        assert total == 1 and items[0]["kb_id"] == KB_ID
