"""静态本体 DB 权威源：种子导入、发布投影、晋升、浏览与向量索引。

守住的三条口径：

1. **DB 是权威源**：seed_data 只导入一次到 `kg_*` 词表，图库静态层是它的一次
   发布投影，发布失败必须留下 failed 记录；
2. **租户隔离**：平台词条 `tenant_id=0` 全平台共享，租户词条只对本租户可见；
   投影时租户节点 id 带 `t{tenant_id}:` 前缀，不会撞平台节点的 id；
3. **向量就绪**：严格发布在向量服务不可用时直接失败；宽松发布只投影结构，
   且绝不把图里已有的向量抹成 null。
"""
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base_class import Base
from app.models.kg_ontology import (
    EMBEDDING_STATE_READY,
    PLATFORM_TENANT_ID,
    RELEASE_STATUS_FAILED,
    RELEASE_STATUS_PROJECTED,
    KgConceptStandardLink,
    KgIndustryStandard,
    KgJobRole,
    KgMajorCategory,
    KgOntologyRelease,
    KgRequiredSkill,
    KgSkillConcept,
    KgSkillConceptLink,
    KgSkillRoleLink,
)
from app.services.knowledge_graph import ontology as kg_ontology
from app.services.knowledge_graph import ontology_store, seed_data

TENANT = 11


class RecordingGraph:
    driver_name = "recorder"

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def run(self, cypher, **params):
        self.calls.append((cypher, params))
        return []


def _session(*, seed: bool = False) -> Session:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        KgIndustryStandard.__table__, KgJobRole.__table__,
        KgRequiredSkill.__table__, KgSkillConcept.__table__,
        KgSkillRoleLink.__table__, KgConceptStandardLink.__table__,
        KgSkillConceptLink.__table__,
        KgMajorCategory.__table__, KgOntologyRelease.__table__,
    ])
    db = Session(engine)
    if seed:
        ontology_store.import_seed(db)
    return db


def _vectors(texts):
    return [[1.0, 0.0, 0.0] for _ in texts]


@pytest.fixture
def graph(monkeypatch) -> RecordingGraph:
    recorder = RecordingGraph()
    monkeypatch.setattr(kg_ontology, "get_graph", lambda: recorder)
    return recorder


# ── 种子导入 ─────────────────────────────────────────────────────────────


def test_import_seed_is_idempotent_and_platform_scoped():
    with _session() as db:
        first = ontology_store.import_seed(db)
        second = ontology_store.import_seed(db)
        assert first == second
        assert first["standards"] == len(seed_data.STANDARDS)
        assert first["job_roles"] == len(seed_data.JOB_ROLES)
        assert first["skills"] == len(seed_data.REQUIRED_SKILLS)
        assert first["concepts"] == len(seed_data.SKILL_CONCEPTS)
        assert all(row.tenant_id == PLATFORM_TENANT_ID
                   for row in db.query(KgSkillConcept).all())


def test_import_seed_marks_changed_name_stale(monkeypatch):
    with _session(seed=True) as db:
        row = db.query(KgSkillConcept).filter(
            KgSkillConcept.code == "concept-springboot").one()
        row.embedding = json.dumps([1.0])
        row.embedding_state = EMBEDDING_STATE_READY
        db.commit()

        patched = [dict(c) for c in seed_data.SKILL_CONCEPTS]
        next(c for c in patched if c["id"] == "concept-springboot")["name"] = "新名字"
        monkeypatch.setattr(ontology_store.seed_data, "SKILL_CONCEPTS", patched)

        ontology_store.import_seed(db)
        db.refresh(row)
        assert row.embedding_state == "stale"


def test_import_seed_includes_major_categories_and_skill_concept_links():
    """专业大类字典与「技能→概念」直接映射都要进 DB。"""
    with _session() as db:
        counts = ontology_store.import_seed(db)
        assert counts["major_categories"] == len(seed_data.MAJOR_CATEGORIES)
        assert counts["skill_concept_links"] == len(
            seed_data.SKILL_REQUIRES_CONCEPT)

        # 每条技能都至少有一个直接概念，差距分析不会因缺映射退回标准级
        skill_codes = {row.code for row in db.query(KgRequiredSkill).all()}
        mapped = {row.skill_code
                  for row in db.query(KgSkillConceptLink).all()}
        assert mapped == skill_codes

        standard = db.query(KgIndustryStandard).filter(
            KgIndustryStandard.code == "std-mohrss-programmer-2022").one()
        assert json.loads(standard.major_categories) == \
            seed_data.STANDARD_MAJOR_CATEGORIES["std-mohrss-programmer-2022"]



# ── 发布投影 ─────────────────────────────────────────────────────────────


def test_publish_projects_platform_nodes_and_records_release(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    monkeypatch.setattr(ontology_store, "_model_name", lambda: "test-model")
    with _session(seed=True) as db:
        release = ontology_store.publish(db, strict_vectors=True)

        assert release["status"] == RELEASE_STATUS_PROJECTED
        assert release["vector_status"] == "ok"
        assert release["node_counts"] == {
            "standards": len(seed_data.STANDARDS),
            "job_roles": len(seed_data.JOB_ROLES),
            "skills": len(seed_data.REQUIRED_SKILLS),
            "concepts": len(seed_data.SKILL_CONCEPTS),
            "total": (len(seed_data.STANDARDS) + len(seed_data.JOB_ROLES)
                      + len(seed_data.REQUIRED_SKILLS)
                      + len(seed_data.SKILL_CONCEPTS)),
        }
        assert release["rel_counts"]["qualifies"] > 0
        # 平台节点 id 直接用 code，tenant_id 归一成 0
        concept_calls = {
            p["id"]: p for c, p in graph.calls
            if "MERGE (n:IndustrySkillConcept {id: $id})" in c}
        assert "concept-springboot" in concept_calls
        assert concept_calls["concept-springboot"]["tenant"] == 0
        # 关系也带 tenant_id（平台级 0），否则带租户过滤的读路径看不到
        rel_call = next(
            p for c, p in graph.calls if "MERGE (a)-[r:QUALIFIES]->(b)" in c)
        assert rel_call["tenant"] == 0

        row = db.query(KgOntologyRelease).order_by(
            KgOntologyRelease.id.desc()).first()
        assert row.status == RELEASE_STATUS_PROJECTED
        assert row.operator_id is None


def test_publish_strict_fails_visibly_without_vectors(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", lambda texts: None)
    with _session(seed=True) as db:
        with pytest.raises(ontology_store.OntologyPublishError) as exc:
            ontology_store.publish(db, strict_vectors=True)
        assert exc.value.status_code == 503
        row = db.query(KgOntologyRelease).one()
        assert row.status == RELEASE_STATUS_FAILED
        assert "向量" in row.error
        assert graph.calls == []  # 失败发生在投影前，图库没被写坏


def test_publish_lenient_projects_structure_and_preserves_existing_embedding(
        graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", lambda texts: None)
    with _session(seed=True) as db:
        release = ontology_store.publish(db, strict_vectors=False)

        assert release["status"] == RELEASE_STATUS_PROJECTED
        assert release["vector_status"] == "degraded"
        concept_cypher = next(
            c for c, _p in graph.calls
            if "IndustrySkillConcept" in c and "n.embedding" in c)
        # 没算出新向量时保留图里的旧向量
        assert "coalesce(n.embedding, $embedding)" in concept_cypher


def test_publish_tenant_rows_get_prefixed_node_id(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    with _session(seed=True) as db:
        db.add(KgSkillConcept(
            tenant_id=TENANT, code="concept-local", name="本校私有概念",
            category="通用"))
        db.commit()

        release = ontology_store.publish(
            db, tenant_id=TENANT, strict_vectors=True)
        assert release["tenant_id"] == TENANT
        assert release["node_counts"]["concepts"] == (
            len(seed_data.SKILL_CONCEPTS) + 1)

        ids = {p["id"] for c, p in graph.calls
               if "MERGE (n:IndustrySkillConcept {id: $id})" in c}
        assert "t11:concept-local" in ids
        assert "concept-springboot" in ids  # 平台概念保持原 id


def test_publish_projects_skill_concept_mapping(graph, monkeypatch):
    """技能 → 概念直接映射投影成 REQUIRES_CONCEPT（差距分析的技能级粒度）。"""
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    with _session(seed=True) as db:
        release = ontology_store.publish(db, strict_vectors=True)

        assert release["rel_counts"]["requires_concept"] == len(
            seed_data.SKILL_REQUIRES_CONCEPT)
        pairs = {
            (p["source"], p["target"]) for c, p in graph.calls
            if "MERGE (a)-[r:REQUIRES_CONCEPT]->(b)" in c}
        assert ("req-springboot", "concept-springboot") in pairs
        # 一个技能可以映射多个概念（如调试 + 单元测试）
        assert ("req-debug-test", "concept-debugging") in pairs
        assert ("req-debug-test", "concept-unit-testing") in pairs
        rel_call = next(
            p for c, p in graph.calls
            if "MERGE (a)-[r:REQUIRES_CONCEPT]->(b)" in c)
        assert rel_call["tenant"] == 0


def test_publish_prunes_stale_nodes_and_relations(graph, monkeypatch):
    """发布按本次词表做差集清理，词表删行后图里不留孤儿。"""
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    with _session(seed=True) as db:
        release = ontology_store.publish(db, strict_vectors=True)
        assert release["pruned"] == {"nodes": 0, "relations": 0}

        prune_calls = [(c, p) for c, p in graph.calls
                       if "DETACH DELETE" in c or "DELETE x" in c]
        node_calls = [(c, p) for c, p in prune_calls if "DETACH DELETE" in c]
        rel_calls = [(c, p) for c, p in prune_calls
                     if "DETACH DELETE" not in c]
        # 四类静态节点各清一次；关系一条语句清四类
        assert len(node_calls) == 4 and len(rel_calls) == 1
        assert all(p["tenant"] == 0 for _c, p in prune_calls)
        assert "req-springboot" in node_calls[2][1]["ids"]
        assert ("req-springboot|REQUIRES_CONCEPT|concept-springboot"
                in rel_calls[0][1]["keys"])


def test_browse_is_platform_plus_current_tenant(monkeypatch):
    with _session(seed=True) as db:
        db.add(KgSkillConcept(
            tenant_id=TENANT, code="concept-local", name="本校私有概念",
            category="通用"))
        db.commit()
        seen = ontology_store.browse(db, tenant_id=TENANT)
        other = ontology_store.browse(db, tenant_id=TENANT + 1)

        mine_ids = {c["id"] for c in seen["concepts"]}
        other_ids = {c["id"] for c in other["concepts"]}
        assert "concept-local" in mine_ids
        assert "concept-local" not in other_ids
        assert "concept-springboot" in other_ids
        # 专业大类字典与技能→概念映射也要在浏览结果里
        assert len(seen["major_categories"]) == len(seed_data.MAJOR_CATEGORIES)
        assert len(seen["skill_concept_links"]) == len(
            seed_data.SKILL_REQUIRES_CONCEPT)
        assert all(item["major_categories"] for item in seen["standards"])


def test_list_releases_is_tenant_scoped(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    with _session(seed=True) as db:
        ontology_store.publish(db, tenant_id=PLATFORM_TENANT_ID)
        ontology_store.publish(db, tenant_id=TENANT)

        platform = ontology_store.list_releases(db, tenant_id=PLATFORM_TENANT_ID)
        tenant = ontology_store.list_releases(db, tenant_id=TENANT)
        assert all(item["tenant_id"] == PLATFORM_TENANT_ID for item in platform)
        # 租户视角 = 平台发布 + 本租户发布（平台级对本租户可见）
        assert [item["tenant_id"] for item in tenant] == [
            TENANT, PLATFORM_TENANT_ID]


# ── 概念晋升 ─────────────────────────────────────────────────────────────


def test_promote_concept_writes_db_and_graph(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    monkeypatch.setattr(ontology_store, "_model_name", lambda: "test-model")
    with _session() as db:
        created = ontology_store.promote_concept(
            db, name="产教融合项目实践", category="通用")
        assert created["created"] is True
        assert created["concept_id"].startswith("concept-promoted-")
        assert created["tenant_id"] == PLATFORM_TENANT_ID

        reused = ontology_store.promote_concept(
            db, name="产教融合项目实践", category="通用")
        assert reused["created"] is False
        assert reused["concept_id"] == created["concept_id"]

        row = db.query(KgSkillConcept).filter(
            KgSkillConcept.code == created["concept_id"]).one()
        assert row.origin == "promoted"
        assert row.embedding_state == EMBEDDING_STATE_READY
        assert row.embedding_model == "test-model"

        projection = next(
            p for c, p in graph.calls if "MERGE (n:IndustrySkillConcept" in c)
        assert projection["origin"] == "promoted"
        assert projection["embedding"] == [1.0, 0.0, 0.0]


def test_promote_concept_links_standard_in_db_and_graph(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    standard_code = seed_data.STANDARDS[0]["id"]
    with _session(seed=True) as db:
        result = ontology_store.promote_concept(
            db, name="新概念", standard_id=standard_code)

        link = db.query(KgConceptStandardLink).filter(
            KgConceptStandardLink.concept_code == result["concept_id"]).one()
        assert link.standard_code == standard_code
        assert link.tenant_id == PLATFORM_TENANT_ID

        relation = next(p for c, p in graph.calls if "ALIGNS_WITH" in c)
        assert relation["source"] == result["concept_id"]
        assert relation["target"] == standard_code


def test_promote_concept_fails_without_vectors_and_leaves_no_row(
        graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", lambda texts: None)
    with _session() as db:
        with pytest.raises(kg_ontology.OntologyActionError) as exc:
            ontology_store.promote_concept(db, name="没有向量的概念")
        assert exc.value.status_code == 503
        assert db.query(KgSkillConcept).count() == 0
        assert graph.calls == []


# ── 向量索引 ─────────────────────────────────────────────────────────────


class TestConceptVectorIndex:
    CONCEPTS = [
        {"id": "c-a", "name": "A", "embedding": [1.0, 0.0, 0.0]},
        {"id": "c-b", "name": "B", "embedding": [0.0, 1.0, 0.0]},
        {"id": "c-c", "name": "C", "embedding": [0.8, 0.6, 0.0]},
        {"id": "c-bad", "name": "脏数据", "embedding": [1.0, 0.0]},
        {"id": "c-empty", "name": "无向量", "embedding": None},
    ]

    def test_top_k_matches_cosine_and_skips_inconsistent_vectors(self):
        index = kg_ontology._ConceptVectorIndex(self.CONCEPTS)
        assert index.has_embeddings
        hits = index.search([0.9, 0.1, 0.0], top_k=2)
        assert [hit["concept_id"] for hit in hits] == ["c-a", "c-c"]
        assert hits[0]["similarity"] > hits[1]["similarity"]
        # 维度不一致 / 无向量的条目仍然可被精确匹配看到，但不参与向量检索
        assert {item["id"] for item in index.items} >= {"c-bad", "c-empty"}

    def test_dimension_is_chosen_by_majority_not_first_row(self):
        """首条是脏数据时不能把整批正常向量都跳过。"""
        index = kg_ontology._ConceptVectorIndex([
            {"id": "c-dirty", "name": "脏数据", "embedding": [1.0, 0.0]},
            {"id": "c-a", "name": "A", "embedding": [1.0, 0.0, 0.0]},
            {"id": "c-b", "name": "B", "embedding": [0.0, 1.0, 0.0]},
            {"id": "c-c", "name": "C", "embedding": [0.0, 0.0, 1.0]},
        ])
        assert index.has_embeddings
        hits = index.search([1.0, 0.0, 0.0], top_k=1)
        assert hits[0]["concept_id"] == "c-a"

    def test_search_falls_back_to_per_item_cosine_on_dimension_mismatch(self):
        index = kg_ontology._ConceptVectorIndex(self.CONCEPTS)
        hits = index.search([1.0, 0.0], top_k=2)
        # 查询维度与矩阵不符：退回逐条 cosine（维度一致的那条能算，其余得 0）
        assert hits[0]["concept_id"] == "c-bad"
        assert hits[0]["similarity"] == 1.0
        assert all(0.0 <= hit["similarity"] <= 1.0 for hit in hits)

    def test_index_is_cached_and_invalidated(self, monkeypatch):
        calls = {"n": 0}

        def loader(tenant_id=None):
            calls["n"] += 1
            return list(self.CONCEPTS)

        monkeypatch.setattr(kg_ontology, "load_concept_embeddings", loader)
        kg_ontology.invalidate_concept_index()

        first = kg_ontology._get_concept_index(TENANT)
        second = kg_ontology._get_concept_index(TENANT)
        assert first is second
        assert calls["n"] == 1

        kg_ontology.invalidate_concept_index()
        third = kg_ontology._get_concept_index(TENANT)
        assert third is not first
        assert calls["n"] == 2

    def test_resolve_texts_hits_through_index(self, monkeypatch):
        monkeypatch.setattr(
            kg_ontology, "load_concept_embeddings",
            lambda tenant_id=None: list(self.CONCEPTS))
        monkeypatch.setattr(
            kg_ontology, "_embed_texts",
            lambda texts: [[1.0, 0.0, 0.0] for _ in texts])
        kg_ontology.invalidate_concept_index()

        results = kg_ontology.resolve_texts(["任意课程技能"], tenant_id=TENANT)
        assert results[0].matched
        assert results[0].concept_id == "c-a"
        # 候选按相似度降序，入队复核时直接可用
        assert results[0].candidates[0]["concept_id"] == "c-a"


# ── 读取侧租户收口 ────────────────────────────────────────────────────────


def test_load_concept_embeddings_scopes_platform_and_tenant(monkeypatch):
    recorder = RecordingGraph()
    monkeypatch.setattr(kg_ontology, "get_graph", lambda: recorder)

    kg_ontology.load_concept_embeddings(TENANT)
    cypher, params = recorder.calls[-1]
    assert "c.tenant_id = 0" in cypher
    assert "c.tenant_id = $tn" in cypher
    assert params["tn"] == TENANT

    # 不传 tenant_id 是平台体检的全量口径：不加租户过滤
    kg_ontology.load_concept_embeddings()
    cypher, _params = recorder.calls[-1]
    assert "c.tenant_id" not in cypher


def test_concept_exists_scopes_tenant(monkeypatch):
    seen: list[dict] = []

    class Graph:
        def run(self, cypher, **params):
            seen.append(params)
            return []

    monkeypatch.setattr(kg_ontology, "get_graph", lambda: Graph())
    assert kg_ontology.concept_exists("concept-x", tenant_id=TENANT) is False
    assert seen[-1]["tn"] == TENANT


def test_all_nodes_and_rels_scope_platform_plus_tenant(monkeypatch):
    """可视化/预览的读路径也是「平台 0 ∪ 本租户」，静态层不再整体豁免。"""
    from app.services.knowledge_graph.store import Neo4jGraph

    seen: list[str] = []

    def run(self, cypher, **params):
        seen.append(cypher)
        return []

    monkeypatch.setattr(Neo4jGraph, "run", run)
    graph = object.__new__(Neo4jGraph)

    graph.all_nodes(tenant_id=TENANT)
    assert "n.tenant_id = $t OR coalesce(n.tenant_id, 0) = 0" in seen[-1]
    graph.all_rels(tenant_id=TENANT)
    assert "r.tenant_id = $t OR coalesce(r.tenant_id, 0) = 0" in seen[-1]


# ── 租户词表 CRUD ────────────────────────────────────────────────────────


class TestTenantVocabularyCRUD:
    def test_entry_create_update_delete_and_platform_readonly(self):
        with _session(seed=True) as db:
            created = ontology_store.create_entry(
                db, kind="concepts", tenant_id=TENANT,
                data={"code": "concept-local", "name": "本校私有概念",
                      "category": "通用"})
            assert created["item"]["tenant_id"] == TENANT
            assert created["needs_publish"] is True

            with pytest.raises(kg_ontology.OntologyActionError) as exc:
                ontology_store.create_entry(
                    db, kind="concepts", tenant_id=TENANT,
                    data={"code": "concept-local", "name": "重复"})
            assert exc.value.status_code == 409

            updated = ontology_store.update_entry(
                db, kind="concepts", tenant_id=TENANT,
                code="concept-local", data={"name": "改名后的概念"})
            assert updated["item"]["name"] == "改名后的概念"

            # 平台词条归平台，租户改不动也删不动
            for action in (
                lambda: ontology_store.update_entry(
                    db, kind="concepts", tenant_id=TENANT,
                    code="concept-springboot", data={"name": "x"}),
                lambda: ontology_store.delete_entry(
                    db, kind="concepts", tenant_id=TENANT,
                    code="concept-springboot"),
            ):
                with pytest.raises(kg_ontology.OntologyActionError) as exc:
                    action()
                assert exc.value.status_code == 404

            deleted = ontology_store.delete_entry(
                db, kind="concepts", tenant_id=TENANT, code="concept-local")
            assert deleted["deleted"] is True and deleted["needs_publish"]
            assert db.query(KgSkillConcept).filter(
                KgSkillConcept.code == "concept-local").count() == 0

    def test_entry_validates_fields_and_references(self):
        with _session(seed=True) as db:
            for data, message in (
                ({"code": "s-1", "name": "技能",
                  "competency_level": "L9"}, "competency_level"),
                ({"code": "s-2", "name": "技能", "unknown": 1}, "字段"),
                ({"code": "s-3", "name": "技能",
                  "standard_code": "std-missing"}, "标准"),
            ):
                with pytest.raises(kg_ontology.OntologyActionError) as exc:
                    ontology_store.create_entry(
                        db, kind="skills", tenant_id=TENANT, data=data)
                assert message in str(exc.value)

            # 平台标准对本租户可见，可以挂过来
            ok = ontology_store.create_entry(
                db, kind="skills", tenant_id=TENANT,
                data={"code": "s-ok", "name": "本校技能",
                      "standard_code": "std-mohrss-programmer-2022"})
            assert ok["item"]["standard_code"] == "std-mohrss-programmer-2022"

            # 标准状态只允许 draft / published / deprecated
            with pytest.raises(kg_ontology.OntologyActionError):
                ontology_store.create_entry(
                    db, kind="standards", tenant_id=TENANT,
                    data={"code": "std-x", "name": "标准", "status": "gone"})

    def test_delete_standard_cascades_links_and_clears_skill_reference(self):
        with _session(seed=True) as db:
            ontology_store.create_entry(
                db, kind="standards", tenant_id=TENANT,
                data={"code": "std-local", "name": "本校标准"})
            ontology_store.create_entry(
                db, kind="skills", tenant_id=TENANT,
                data={"code": "skill-local", "name": "本校技能",
                      "standard_code": "std-local"})
            ontology_store.create_link(
                db, kind="concept-standard", tenant_id=TENANT,
                left="concept-springboot", right="std-local")

            ontology_store.delete_entry(
                db, kind="standards", tenant_id=TENANT, code="std-local")

            skill = db.query(KgRequiredSkill).filter(
                KgRequiredSkill.code == "skill-local").one()
            assert skill.standard_code == ""
            assert db.query(KgConceptStandardLink).filter(
                KgConceptStandardLink.tenant_id == TENANT).count() == 0

    def test_link_create_delete_and_cascade(self):
        with _session(seed=True) as db:
            created = ontology_store.create_link(
                db, kind="skill-concept", tenant_id=TENANT,
                left="req-springboot", right="concept-springboot")
            assert created["tenant_id"] == TENANT

            with pytest.raises(kg_ontology.OntologyActionError) as exc:
                ontology_store.create_link(
                    db, kind="skill-concept", tenant_id=TENANT,
                    left="req-springboot", right="concept-springboot")
            assert exc.value.status_code == 409

            with pytest.raises(kg_ontology.OntologyActionError) as exc:
                ontology_store.create_link(
                    db, kind="skill-concept", tenant_id=TENANT,
                    left="req-missing", right="concept-springboot")
            assert exc.value.status_code == 404

            # 删技能级联清掉它自己的关系行
            ontology_store.create_entry(
                db, kind="skills", tenant_id=TENANT,
                data={"code": "skill-local", "name": "本校技能"})
            ontology_store.create_entry(
                db, kind="job-roles", tenant_id=TENANT,
                data={"code": "role-local", "name": "本校岗位"})
            ontology_store.create_link(
                db, kind="skill-role", tenant_id=TENANT,
                left="skill-local", right="role-local")
            ontology_store.create_link(
                db, kind="skill-concept", tenant_id=TENANT,
                left="skill-local", right="concept-springboot")

            ontology_store.delete_entry(
                db, kind="skills", tenant_id=TENANT, code="skill-local")
            assert db.query(KgSkillRoleLink).filter(
                KgSkillRoleLink.tenant_id == TENANT,
                KgSkillRoleLink.skill_code == "skill-local").count() == 0
            assert db.query(KgSkillConceptLink).filter(
                KgSkillConceptLink.tenant_id == TENANT,
                KgSkillConceptLink.skill_code == "skill-local").count() == 0

            # 删除关系行本身
            deleted = ontology_store.delete_link(
                db, kind="skill-concept", tenant_id=TENANT,
                left="req-springboot", right="concept-springboot")
            assert deleted["deleted"] is True


# ── 精确待发布状态 ──────────────────────────────────────────────────────


def test_status_reports_exact_add_update_remove(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    monkeypatch.setattr(ontology_store, "_model_name", lambda: "test-model")
    with _session(seed=True) as db:
        ontology_store.publish(db, strict_vectors=True)

        clean = ontology_store.ontology_status(db, tenant_id=PLATFORM_TENANT_ID)
        assert clean["dirty"] is False
        assert clean["diff_available"] is True
        assert clean["changes"]["added"]["total"] == 0
        assert clean["changes"]["updated"]["total"] == 0
        assert clean["changes"]["removed"]["total"] == 0
        assert clean["counts"]["standards"] == len(seed_data.STANDARDS)

        # 只改一个不参与旧指纹的字段（status），也必须被精确识别
        standard = db.query(KgIndustryStandard).filter(
            KgIndustryStandard.code == "std-1x-webfrontend-mid").one()
        standard.status = "deprecated"
        db.commit()
        changed = ontology_store.ontology_status(
            db, tenant_id=PLATFORM_TENANT_ID)
        assert changed["dirty"] is True
        assert changed["changes"]["updated"] == {
            "total": 1,
            "items": [{
                "kind": "standards", "table": "kg_industry_standard",
                "tenant_id": 0, "key": "std-1x-webfrontend-mid",
                "name": standard.name,
            }],
        }

        # 新增概念 + 关系，发布后状态恢复干净
        db.add(KgSkillConcept(
            tenant_id=PLATFORM_TENANT_ID, code="concept-status-test",
            name="状态测试概念", category="通用"))
        db.commit()
        ontology_store.create_link(
            db, kind="skill-concept", tenant_id=PLATFORM_TENANT_ID,
            left="req-springboot", right="concept-status-test")
        added = ontology_store.ontology_status(
            db, tenant_id=PLATFORM_TENANT_ID)
        added_kinds = {
            item["kind"] for item in added["changes"]["added"]["items"]}
        assert added["changes"]["added"]["total"] == 2
        assert added_kinds == {"concepts", "skill_concept_links"}

        ontology_store.publish(db, strict_vectors=True)
        assert ontology_store.ontology_status(
            db, tenant_id=PLATFORM_TENANT_ID)["dirty"] is False

        ontology_store.delete_link(
            db, kind="skill-concept", tenant_id=PLATFORM_TENANT_ID,
            left="req-springboot", right="concept-status-test")
        db.query(KgSkillConcept).filter(
            KgSkillConcept.code == "concept-status-test").delete()
        db.commit()
        removed = ontology_store.ontology_status(
            db, tenant_id=PLATFORM_TENANT_ID)
        assert removed["dirty"] is True
        assert removed["changes"]["removed"]["total"] == 2
        assert {item["kind"] for item in
                removed["changes"]["removed"]["items"]} == {
            "concepts", "skill_concept_links"}

        ontology_store.publish(db, strict_vectors=True)
        assert ontology_store.ontology_status(
            db, tenant_id=PLATFORM_TENANT_ID)["dirty"] is False


def test_status_keeps_platform_and_tenant_releases_separate(graph, monkeypatch):
    """平台发布过、租户没变时，不能误报租户有待发布修改。"""
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    monkeypatch.setattr(ontology_store, "_model_name", lambda: "test-model")
    with _session(seed=True) as db:
        ontology_store.publish(db, tenant_id=PLATFORM_TENANT_ID)
        db.add(KgSkillConcept(
            tenant_id=TENANT, code="concept-status-local",
            name="本组织概念", category="通用"))
        db.commit()

        before = ontology_store.ontology_status(db, tenant_id=TENANT)
        assert before["dirty"] is True
        assert before["tenant_release"] is None
        assert before["platform_release"] is not None
        assert any(item["tenant_id"] == TENANT
                   for item in before["changes"]["added"]["items"])

        ontology_store.publish(
            db, tenant_id=TENANT, strict_vectors=True)
        assert ontology_store.ontology_status(
            db, tenant_id=TENANT)["dirty"] is False

        # 平台词条变化并发布：租户图上的平台部分也已更新，不应误报
        standard = db.query(KgIndustryStandard).filter(
            KgIndustryStandard.code == "std-1x-webfrontend-mid").one()
        standard.status = "deprecated"
        db.commit()
        ontology_store.publish(
            db, tenant_id=PLATFORM_TENANT_ID, strict_vectors=True)
        platform_published = ontology_store.ontology_status(
            db, tenant_id=TENANT)
        assert platform_published["dirty"] is False
        assert platform_published["diff_available"] is True

        # 租户自己改一条，才应报待发布
        concept = db.query(KgSkillConcept).filter(
            KgSkillConcept.tenant_id == TENANT,
            KgSkillConcept.code == "concept-status-local").one()
        concept.name = "本组织概念（改名）"
        db.commit()
        tenant_changed = ontology_store.ontology_status(db, tenant_id=TENANT)
        assert tenant_changed["dirty"] is True
        assert tenant_changed["changes"]["updated"]["total"] == 1
        item = tenant_changed["changes"]["updated"]["items"][0]
        assert item["tenant_id"] == TENANT
        assert item["key"] == "concept-status-local"


def test_status_without_snapshot_falls_back_to_fingerprint(graph, monkeypatch):
    """历史发布没有快照时，只能回答 dirty，不能伪造增删改明细。"""
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    with _session(seed=True) as db:
        ontology_store.publish(db, strict_vectors=True)
        release = db.query(KgOntologyRelease).one()
        release.snapshot = None
        db.commit()

        clean = ontology_store.ontology_status(
            db, tenant_id=PLATFORM_TENANT_ID)
        assert clean["dirty"] is False
        assert clean["diff_available"] is False
        assert clean["changes"] is None

        concept = db.query(KgSkillConcept).filter(
            KgSkillConcept.code == "concept-springboot").one()
        concept.name = "改名后的概念"
        db.commit()
        dirty = ontology_store.ontology_status(
            db, tenant_id=PLATFORM_TENANT_ID)
        assert dirty["dirty"] is True
        assert dirty["diff_available"] is False
        assert dirty["changes"] is None


def test_list_releases_exact_filters_own_scope(graph, monkeypatch):
    monkeypatch.setattr(kg_ontology, "_embed_texts", _vectors)
    with _session(seed=True) as db:
        ontology_store.publish(db, tenant_id=PLATFORM_TENANT_ID)
        ontology_store.publish(db, tenant_id=TENANT, strict_vectors=True)

        assert [item["tenant_id"] for item in ontology_store.list_releases(
            db, tenant_id=TENANT, exact=True)] == [TENANT]
        assert [item["tenant_id"] for item in ontology_store.list_releases(
            db, tenant_id=PLATFORM_TENANT_ID, exact=True)] == [
            PLATFORM_TENANT_ID]


# ── 平台词条 CRUD（超管范围）─────────────────────────────────────────────


def test_platform_entries_links_can_be_edited_and_cascade():
    with _session(seed=True) as db:
        created = ontology_store.create_entry(
            db, kind="standards", tenant_id=PLATFORM_TENANT_ID,
            data={"code": "std-platform-edit", "name": "平台可编辑标准"})
        assert created["item"]["tenant_id"] == PLATFORM_TENANT_ID
        assert created["needs_publish"] is True

        skill = ontology_store.create_entry(
            db, kind="skills", tenant_id=PLATFORM_TENANT_ID,
            data={"code": "skill-platform-edit", "name": "平台可编辑技能",
                  "standard_code": "std-platform-edit"})
        assert skill["item"]["standard_code"] == "std-platform-edit"

        updated = ontology_store.update_entry(
            db, kind="standards", tenant_id=PLATFORM_TENANT_ID,
            code="std-platform-edit", data={"status": "deprecated"})
        assert updated["item"]["status"] == "deprecated"

        link = ontology_store.create_link(
            db, kind="skill-concept", tenant_id=PLATFORM_TENANT_ID,
            left="skill-platform-edit", right="concept-springboot")
        assert link["tenant_id"] == PLATFORM_TENANT_ID

        ontology_store.delete_entry(
            db, kind="standards", tenant_id=PLATFORM_TENANT_ID,
            code="std-platform-edit")
        row = db.query(KgRequiredSkill).filter(
            KgRequiredSkill.code == "skill-platform-edit").one()
        assert row.standard_code == ""

        ontology_store.delete_entry(
            db, kind="skills", tenant_id=PLATFORM_TENANT_ID,
            code="skill-platform-edit")
        assert db.query(KgSkillConceptLink).filter(
            KgSkillConceptLink.skill_code == "skill-platform-edit").count() == 0
