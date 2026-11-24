"""对齐待复核队列（`kg_alignment_candidates`）的读写与复核动作。

背景：知识点与标准概念做向量对齐时，低于阈值的候选以前**直接丢弃** ——
`AlignmentResult.candidates` 只在内存里活一次，随任务删除一起消失；
「连候选都没有」的知识点更是连痕迹都没有。现在它们落库成有状态的队列，
这个文件守住这些约定：

1. 所有**未命中**的都入队，带候选的和没带候选的都要；
2. 按租户 + 可见知识库隔离；
3. 同一任务重跑幂等（不会堆重复），但人工已复核的记录不被抹掉；
4. 通过会补 RESOLVED_TO、驳回只改状态、晋升会建全局概念并关联；
5. 复核动作失败（概念不存在 / 知识点不存在 / 已复核）不留下半截状态。
"""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base_class import Base
from app.models.kg_alignment import (
    ALIGNMENT_STATUS_APPROVED,
    ALIGNMENT_STATUS_REJECTED,
    KgAlignmentCandidate,
)
from app.models.kg_ontology import (
    KgConceptStandardLink,
    KgIndustryStandard,
    KgJobRole,
    KgMajorCategory,
    KgOntologyRelease,
    KgRequiredSkill,
    KgSkillConcept,
    KgSkillRoleLink,
)
from app.services.knowledge_graph import alignment_queue
from app.services.knowledge_graph import ontology as kg_ontology
from app.services.knowledge_graph.ontology import AlignmentResult

TENANT_A = 1
TENANT_B = 2
KB_ID = 7
TASK_ID = "t-align"

KP_TEXT = "Spring全家桶快速上手"
KP_NODE_ID = f"kb{KB_ID}:kp:{KP_TEXT}"


def _session() -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        KgAlignmentCandidate.__table__,
        KgIndustryStandard.__table__, KgJobRole.__table__,
        KgRequiredSkill.__table__, KgSkillConcept.__table__,
        KgSkillRoleLink.__table__, KgConceptStandardLink.__table__,
        KgMajorCategory.__table__, KgOntologyRelease.__table__,
    ])
    return Session(engine)


def _alignments() -> list[AlignmentResult]:
    return [
        # 未命中 + 有候选 -> 入队（等人挑一个）
        AlignmentResult(text=KP_TEXT, matched=False, candidates=[
            {"concept_id": "concept-springboot", "concept_name": "SpringBoot框架开发",
             "similarity": 0.62},
        ], degrade_reason="最高相似度 0.62 未达阈值 0.70"),
        # 已命中 -> 不入队
        AlignmentResult(text="面向对象编程", matched=True,
                        concept_id="concept-oop", similarity=0.91),
        # 未命中且连候选都没有 -> 也要入队（「词库里根本没有」最需要被看见）
        AlignmentResult(text="与技能无关的一句套话", matched=False,
                        degraded=True,
                        degrade_reason="向量服务不可用，已降级为精确名称匹配"),
    ]


class _FakeGraph:
    """只实现复核动作用到的那几条 Cypher 的最小图库替身。"""

    driver_name = "fake"

    def __init__(self, *, concepts=(), standards=(), kps=(), by_name=None):
        self.concepts = set(concepts)
        self.standards = set(standards)
        self.kps = set(kps)
        self.by_name = dict(by_name or {})
        self.calls: list[tuple[str, dict]] = []
        self.embedding_nulls: set[str] = set()

    def run(self, cypher: str, **params):
        self.calls.append((cypher, params))
        query = " ".join(cypher.split())
        if "MATCH (c:IndustrySkillConcept {id: $cid})" in query \
                and "MATCH (k:KnowledgePoint {id: $kid, tenant_id: $tn})" in query:
            linked = (params["cid"] in self.concepts
                      and (params["kid"], params["tn"]) in self.kps)
            return [{"kid": params["kid"]}] if linked else []
        if "RETURN c.id AS id LIMIT 1" in query:
            return [{"id": params["cid"]}] if params["cid"] in self.concepts else []
        if "RETURN s.id AS id LIMIT 1" in query:
            return [{"id": params["sid"]}] if params["sid"] in self.standards else []
        if "WHERE c.name = $name" in query:
            concept_id = self.by_name.get(params["name"])
            if not concept_id:
                return []
            return [{"id": concept_id, "name": params["name"],
                     "has_embedding": concept_id not in self.embedding_nulls}]
        if "MERGE (c:IndustrySkillConcept {id: $cid})" in query:
            self.concepts.add(params["cid"])
            self.by_name[params["name"]] = params["cid"]
            return []
        if "MERGE (n:IndustrySkillConcept {id: $id})" in query:
            # ontology_store 的投影语句（变量名 n、参数名 id）
            self.concepts.add(params["id"])
            self.by_name[params["name"]] = params["id"]
            return []
        return []


@pytest.fixture
def fake_graph(monkeypatch):
    graph = _FakeGraph(
        concepts={"concept-springboot", "concept-oop"},
        kps={(KP_NODE_ID, TENANT_A),
             (f"kb{KB_ID}:kp:与技能无关的一句套话", TENANT_A)},
    )
    monkeypatch.setattr(kg_ontology, "get_graph", lambda: graph)
    return graph


def _enqueue(db: Session, *, tenant_id: int = TENANT_A, task_id: str = TASK_ID):
    return alignment_queue.enqueue_pending(
        db, tenant_id=tenant_id, kb_id=KB_ID, task_id=task_id,
        alignments=_alignments())


def _only_text(db: Session, text: str) -> KgAlignmentCandidate:
    return db.query(KgAlignmentCandidate).filter(
        KgAlignmentCandidate.text == text).one()


def test_all_unmatched_items_are_enqueued_with_reason():
    with _session() as db:
        saved = _enqueue(db)
        assert saved == 2

        items, total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[KB_ID])
        assert total == 2
        by_text = {item["text"]: item for item in items}
        with_candidates = by_text[KP_TEXT]
        assert with_candidates["status"] == "pending"
        assert with_candidates["kb_id"] == KB_ID
        assert with_candidates["kp_node_id"] == ""
        assert with_candidates["degrade_reason"] == "最高相似度 0.62 未达阈值 0.70"
        # 候选要能原样读回来（复核时靠它挑概念）
        assert with_candidates["candidates"][0]["concept_name"] == "SpringBoot框架开发"
        assert with_candidates["candidates"][0]["similarity"] == 0.62

        # 没有候选的也在队列里，且原因可见
        without = by_text["与技能无关的一句套话"]
        assert without["candidates"] == []
        assert without["degrade_reason"] == "向量服务不可用，已降级为精确名称匹配"


def test_queue_is_tenant_scoped():
    with _session() as db:
        _enqueue(db)
        _, mine = alignment_queue.list_pending(db, tenant_id=TENANT_A, kb_ids=[KB_ID])
        other, theirs = alignment_queue.list_pending(
            db, tenant_id=TENANT_B, kb_ids=[KB_ID])
        assert mine == 2
        assert theirs == 0 and other == []


def test_rerun_is_idempotent_but_keeps_reviewed_rows():
    """同一任务重跑不堆重复；人工已复核的那条不能被重跑清掉。"""
    with _session() as db:
        _enqueue(db)
        # 人工驳回其中一条
        row = _only_text(db, KP_TEXT)
        row.status = ALIGNMENT_STATUS_REJECTED
        db.commit()

        _enqueue(db)

        # 待复核仍是 2 条（重跑写回的），已复核的那条还在
        _, pending_total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[KB_ID])
        assert pending_total == 2
        assert db.query(KgAlignmentCandidate).count() == 3
        reviewed, reviewed_total = alignment_queue.list_pending(
            db, tenant_id=TENANT_A, kb_ids=[KB_ID],
            status=ALIGNMENT_STATUS_REJECTED)
        assert reviewed_total == 1 and reviewed[0]["status"] == ALIGNMENT_STATUS_REJECTED


def test_list_pending_filters_by_visible_kb_ids():
    """**可见知识库之外的一条都不返回**（本次修复的核心）。

    候选带着 kb_id，只按租户过滤的话同租户任何人都会看到别人 PRIVATE /
    别人组织 SCOPE 的库里的知识点 —— 而「看不到那个库」恰恰是这两种库的常态。
    """
    with _session() as db:
        _enqueue(db)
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
        assert total == 2 and all(item["kb_id"] == KB_ID for item in items)


def test_review_candidate_links_concept_and_uses_candidate_similarity(fake_graph):
    with _session() as db:
        _enqueue(db)
        row = _only_text(db, KP_TEXT)

        item = alignment_queue.review_candidate(
            db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
            reviewer_id=42, concept_id="concept-springboot", remark="确认")

        assert item["status"] == ALIGNMENT_STATUS_APPROVED
        assert item["resolved_concept_id"] == "concept-springboot"
        assert item["promoted"] is False
        assert item["reviewer_id"] == 42
        assert item["reviewed_at"] is not None

        link_call = next(
            params for cypher, params in fake_graph.calls
            if "MERGE (k)-[r:RESOLVED_TO]->(c)" in " ".join(cypher.split()))
        assert link_call["kid"] == f"kb{KB_ID}:kp:{KP_TEXT}"
        assert link_call["sim"] == 0.62
        assert link_call["tn"] == TENANT_A


def test_review_candidate_refuses_missing_concept_and_keeps_row_pending(fake_graph):
    with _session() as db:
        _enqueue(db)
        row = _only_text(db, KP_TEXT)

        with pytest.raises(alignment_queue.AlignmentReviewError) as exc:
            alignment_queue.review_candidate(
                db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
                reviewer_id=42, concept_id="concept-not-exist")

        assert exc.value.status_code == 404
        db.refresh(row)
        assert row.status == "pending"


def test_review_candidate_reports_missing_knowledge_point(fake_graph):
    """知识点节点已被重新导入/删除时，不能假装关联成功。"""
    fake_graph.kps.clear()
    with _session() as db:
        _enqueue(db)
        row = _only_text(db, KP_TEXT)

        with pytest.raises(alignment_queue.AlignmentReviewError) as exc:
            alignment_queue.review_candidate(
                db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
                reviewer_id=42, concept_id="concept-springboot")

        assert exc.value.status_code == 409
        db.refresh(row)
        assert row.status == "pending"


def test_review_is_scoped_to_visible_kb_and_pending_state(fake_graph):
    with _session() as db:
        _enqueue(db)
        row = _only_text(db, KP_TEXT)

        with pytest.raises(alignment_queue.AlignmentReviewError) as exc:
            alignment_queue.review_candidate(
                db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[],
                reviewer_id=42, concept_id="concept-springboot")
        assert exc.value.status_code == 404

        alignment_queue.review_candidate(
            db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
            reviewer_id=42, concept_id="concept-springboot")
        with pytest.raises(alignment_queue.AlignmentReviewError) as exc:
            alignment_queue.reject_candidate(
                db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
                reviewer_id=42)
        assert exc.value.status_code == 409


def test_reject_only_changes_queue_state(fake_graph):
    with _session() as db:
        _enqueue(db)
        row = _only_text(db, KP_TEXT)

        item = alignment_queue.reject_candidate(
            db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
            reviewer_id=42, remark="不是标准技能")

        assert item["status"] == ALIGNMENT_STATUS_REJECTED
        assert item["remark"] == "不是标准技能"
        assert fake_graph.calls == []


def test_promote_creates_concept_with_embedding_and_links(fake_graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts",
                        lambda texts: [[0.1, 0.2, 0.3] for _ in texts])
    with _session() as db:
        _enqueue(db)
        row = _only_text(db, "与技能无关的一句套话")

        item = alignment_queue.promote_candidate(
            db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
            reviewer_id=7, name="产教融合项目实践",
            category="通用", standard_id=None, remark="新增标准")

        assert item["status"] == ALIGNMENT_STATUS_APPROVED
        assert item["promoted"] is True
        assert item["resolved_concept_id"].startswith("concept-promoted-")
        assert item["concept"]["created"] is True

        concept_cypher = next(
            cypher for cypher, _params in fake_graph.calls
            if "MERGE (n:IndustrySkillConcept {id: $id})" in " ".join(cypher.split()))
        assert "n.origin=$origin" in " ".join(concept_cypher.split())
        concept_call = next(
            params for cypher, params in fake_graph.calls
            if "MERGE (n:IndustrySkillConcept {id: $id})" in " ".join(cypher.split()))
        assert concept_call["origin"] == "promoted"
        assert concept_call["embedding"] == [0.1, 0.2, 0.3]
        assert concept_call["tenant"] == 0

        link_call = next(
            params for cypher, params in fake_graph.calls
            if "MERGE (k)-[r:RESOLVED_TO]->(c)" in " ".join(cypher.split()))
        assert link_call["sim"] == 1.0


def test_promote_fails_visibly_when_embedding_unavailable(fake_graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", lambda texts: None)
    with _session() as db:
        _enqueue(db)
        row = _only_text(db, "与技能无关的一句套话")

        with pytest.raises(kg_ontology.OntologyActionError) as exc:
            alignment_queue.promote_candidate(
                db, candidate_id=row.id, tenant_id=TENANT_A, kb_ids=[KB_ID],
                reviewer_id=7, name="产教融合项目实践")

        assert exc.value.status_code == 503
        db.refresh(row)
        assert row.status == "pending"