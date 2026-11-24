"""产教融合知识图谱（新架构）测试：Schema/约束、本体种子、向量对齐、
ETL 写锁与幂等、防御性推理。Mock 驱动全覆盖；真实 Neo4j（可选，
TEST_NEO4J_URI）验证约束创建与 Cypher 写锁语句。
"""
import asyncio
import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base_class import Base
from app.models.kg_ontology import (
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
from app.services.knowledge_graph import (
    ingestion,
    ontology,
    ontology_store,
    reasoning,
    schema as kg_schema,
    seed_data,
)

_ONTOLOGY_TABLES = [
    KgIndustryStandard.__table__, KgJobRole.__table__,
    KgRequiredSkill.__table__, KgSkillConcept.__table__,
    KgSkillRoleLink.__table__, KgConceptStandardLink.__table__,
    KgSkillConceptLink.__table__,
    KgMajorCategory.__table__, KgOntologyRelease.__table__,
]


def _ontology_session() -> Session:
    """内存 SQLite + 本体 9 张表（测试只碰词表，不碰业务库）。"""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=_ONTOLOGY_TABLES)
    return Session(engine)


@pytest.fixture
def ontology_db():
    db = _ontology_session()
    try:
        yield db
    finally:
        db.close()


# ═══════════════ 真机 Neo4j 夹具（这些用例原来跑在 SQLite 假存储上） ═══════════════
#
# 生产代码里已经没有任何假图存储：`get_graph()` 只返回 Neo4j，连不上直接抛错。
# 所以这些用例统一打真 Neo4j。两条规则决定了夹具的形态：
#
# 1. **静态本体层全平台共享（方案 B）**：IndustryStandard / JobRole / RequiredSkill /
#    IndustrySkillConcept 的唯一约束建在 `id` 上，全平台共享一份；任何租户均可读写，
#    读路径全面豁免租户过滤；各租户对齐的 RESOLVED_TO 边按租户隔离。
# 2. **动态层必须与真实数据隔离**：课程/知识点/实训/工具这类节点一律用独立的
#    `TEST_KB_ID`（id 形如 `kb99994:*`）与 `TEST_TASK_ID`，用例结束按它们精确清理，
#    绝不删静态本体，也不碰任何真实知识库的图谱。

TEST_TENANT = 1
TEST_KB_ID = 99994
TEST_TASK_ID = "kg-test"
# 推理用例自己造的动态节点（学生 / 能力基线）也带测试前缀，便于精确回收
TEST_NODE_PREFIX = "kgtest:"


def _neo4j_or_skip():
    import os

    from app.services.knowledge_graph.store import GraphUnavailable, Neo4jGraph

    uri = os.environ.get("TEST_NEO4J_URI", "bolt://106.75.245.188:7687")
    password = os.environ.get("TEST_NEO4J_PASSWORD", "123456@bkl")
    try:
        return Neo4jGraph(uri=uri, user="neo4j", password=password)
    except GraphUnavailable as exc:
        pytest.skip(f"测试 Neo4j 不可达：{exc}")


def _purge_test_data(graph) -> None:
    """清掉本套用例写进 tenant 1 的动态层数据，**不碰静态本体**。

    只按「测试专用的 kb 前缀 / task_id / 节点 id 前缀」三个条件删，静态层四类
    （id 不带这些前缀、也不带 task_id）一条都不会被匹配到。
    """
    graph.run(
        "MATCH (n) WHERE n.tenant_id = $t AND "
        "(n.id STARTS WITH $kb_prefix OR n.task_id = $task "
        " OR n.id STARTS WITH $node_prefix) "
        "DETACH DELETE n",
        t=TEST_TENANT, kb_prefix=f"kb{TEST_KB_ID}:", task=TEST_TASK_ID,
        node_prefix=TEST_NODE_PREFIX)


@pytest.fixture
def graph():
    """真机 Neo4j；用例前后都只回收本套用例写进去的动态层数据。

    前后各清一次：上一次跑到一半崩掉留下的残渣不该把这一次的结果搅乱。
    """
    g = _neo4j_or_skip()
    try:
        _purge_test_data(g)
        yield g
    finally:
        try:
            _purge_test_data(g)
        finally:
            g.close()


# ═══════════════════════════ 模块 1：Schema 与约束 ═══════════════════════


class TestSchema:
    def test_labels_exactly_match_spec(self):
        """Schema 规范 11 类节点，一个不多一个不少。"""
        assert set(kg_schema.NODE_LABELS) == {
            "IndustryStandard", "JobRole", "RequiredSkill",
            "IndustrySkillConcept",
            "ProgramMajor", "CourseInstance", "KnowledgePoint",
            "PracticumProject", "ToolTechnology",
            "Student", "CompetencyBaseline",
        }

    def test_relationships_exactly_match_spec(self):
        assert set(kg_schema.RELATIONSHIP_TYPES) == {
            "CURRENT_COMPETENCY", "HAS_ENROLLMENT", "HAS_COURSE", "CONTAINS",
            "PRACTICED_BY", "USES", "RESOLVED_TO", "ALIGNS_WITH",
            "MANDATES", "QUALIFIES", "PREREQUISITE_OF", "REQUIRES_CONCEPT",
        }

    def test_invented_types_rejected(self):
        with pytest.raises(ValueError):
            kg_schema.safe_label("NewEntity")
        with pytest.raises(ValueError):
            kg_schema.safe_relationship("MAPS_TO_SKILL")  # 旧关系，已废除
        with pytest.raises(ValueError):
            kg_schema.safe_label("CourseInstance; DETACH DELETE n")  # 注入

    def test_constraints_cover_all_labels(self):
        statements = kg_schema.constraint_statements()
        unique = [c for kind, c in statements if kind == "unique_id"]
        assert len(unique) == len(kg_schema.NODE_LABELS)
        assert all("REQUIRE n.id IS UNIQUE" in c for c in unique)
        assert all("IF NOT EXISTS" in c for kind, c in statements)

    def test_constraint_init_on_real_db(self, graph):
        """约束初始化在真 Neo4j 上幂等执行（约束建在 Label 上，与租户无关）。"""
        created = graph.init_constraints()
        assert created["unique_id"] >= len(kg_schema.NODE_LABELS)


# ═══════════════════════════ 模块 2：本体种子 ═══════════════════════════


class TestOntologySeeding:
    """静态本体种子。

    ⚠️ 静态层的 id 是**全局唯一**的（约束建在 `id` 上、不含 tenant_id），方案 B 下
    它是**全平台共享的一份**：任何租户触发 seed 都是幂等 MERGE（不会重复建节点，
    也不会 ConstraintValidationFailed）。所以这些用例**只写不改存量语义**：seed 本身
    幂等，结束时也**不删**（删了就把真实本体清掉了）。
    """

    STATIC_LABELS = ("IndustryStandard", "JobRole", "RequiredSkill",
                     "IndustrySkillConcept")

    def _static_count(self, graph) -> int:
        """静态层节点总数（**不按租户过滤**）。

        方案 B 下静态本体全平台共享，节点上的 tenant_id 只是「谁先灌的」溯源、不参与
        过滤 —— 这里必须全局计数，否则先灌本体的若是别的租户，本用例会误判成 0。
        """
        rows = graph.run(
            "MATCH (n) WHERE any(l IN labels(n) WHERE l IN $labels) "
            "RETURN count(n) AS c",
            labels=list(self.STATIC_LABELS))
        return rows[0]["c"] if rows else 0

    def test_seed_creates_static_network(self, graph, ontology_db, monkeypatch):
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        counts = ontology.seed_ontology(ontology_db)
        assert counts["standards"] == len(seed_data.STANDARDS)
        assert counts["job_roles"] == len(seed_data.JOB_ROLES)
        assert counts["skills"] == len(seed_data.REQUIRED_SKILLS)
        assert counts["concepts"] == len(seed_data.SKILL_CONCEPTS)
        assert counts["skill_role_links"] > 0
        assert counts["release_id"] > 0
        # 静态因果链可遍历：标准 -> 必备技能 -> 岗位（静态层全局共享，不按租户过滤）
        rows = graph.run(
            "MATCH (r:RequiredSkill {id: $id})"
            "-[:QUALIFIES]->(j:JobRole) RETURN j.name AS name",
            id="req-springboot")
        assert any(r["name"] == "Java 后端开发工程师" for r in rows)

    def test_seed_idempotent(self, graph, ontology_db, monkeypatch):
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        first = ontology.seed_ontology(ontology_db)
        second = ontology.seed_ontology(ontology_db)
        # 发布记录每次都是新的，比较词表计数即可
        first.pop("release_id")
        second.pop("release_id")
        assert first == second
        # 只数静态层四类：动态层节点不属于本用例，别把它们算进来
        assert self._static_count(graph) == (
            len(seed_data.STANDARDS) + len(seed_data.JOB_ROLES)
            + len(seed_data.REQUIRED_SKILLS) + len(seed_data.SKILL_CONCEPTS)
        )

    def test_seed_projects_skill_concept_mapping(self, graph, ontology_db,
                                                monkeypatch):
        """技能→概念直接映射投影成 REQUIRES_CONCEPT，差距分析才能按技能取概念。"""
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        ontology.seed_ontology(ontology_db)

        rows = graph.run(
            "MATCH (s:RequiredSkill {id: $id})"
            "-[:REQUIRES_CONCEPT]->(c:IndustrySkillConcept) "
            "RETURN c.id AS id",
            id="req-debug-test")
        assert {row["id"] for row in rows} == {
            "concept-debugging", "concept-unit-testing"}
        # 每条种子技能都被映射到至少一个概念
        rows = graph.run(
            "MATCH (s:RequiredSkill) WHERE s.id STARTS WITH 'req-' "
            "AND NOT (s)-[:REQUIRES_CONCEPT]->(:IndustrySkillConcept) "
            "RETURN count(s) AS c")
        assert rows[0]["c"] == 0


    def test_multi_tenant_seed_and_load_concept_embeddings(
            self, graph, ontology_db, monkeypatch):
        """平台词表播种一次，任何租户都能读到共享概念。"""
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        counts = ontology.seed_ontology(ontology_db)
        assert counts["standards"] == len(seed_data.STANDARDS)
        assert counts["concepts"] == len(seed_data.SKILL_CONCEPTS)

        # 租户 998 读取概念：平台级（tenant_id=0）对本租户可见
        concepts = ontology.load_concept_embeddings(998)
        assert len(concepts) >= len(seed_data.SKILL_CONCEPTS)
        assert any(c["id"] == "concept-springboot" for c in concepts)

        # 不传 tenant_id 读取：同样返回全量共享标准概念（平台体检口径）
        global_concepts = ontology.load_concept_embeddings()
        assert len(global_concepts) == len(concepts)

    def test_force_recomputes_concept_embeddings(self, ontology_db, monkeypatch):
        """概念向量：默认缺失才补、force 用当前模型重算；服务不可用绝不抹掉旧值。

        用记录 Cypher 的替身验证 DB → 图投影，不往真库写测试向量。
        """
        seen: list[tuple[str, dict]] = []

        class RecordingGraph:
            driver_name = "recorder"

            def run(self, cypher, **params):
                seen.append((cypher, params))
                return []

        recorder = RecordingGraph()
        monkeypatch.setattr(ontology, "get_graph", lambda: recorder)
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)

        ontology_store.import_seed(ontology_db)
        # 向量服务不可用：宽松发布，结构先上，概念向量留空
        ontology_store.publish(
            ontology_db, force=False, strict_vectors=False)
        rows = ontology_db.query(KgSkillConcept).all()
        assert all(r.embedding is None for r in rows)
        # 图里存量向量不能被抹成 null（投影用 coalesce 保留）
        concept_cypher = next(
            c for c, _p in seen if "IndustrySkillConcept" in c and "n.embedding" in c)
        assert "coalesce(n.embedding, $embedding)" in concept_cypher

        # 服务恢复后 force 重算：DB 与图投影都拿到新向量
        def fake_embed(texts):
            return [[1.0, 0.0, 0.0] for _ in texts]

        monkeypatch.setattr(ontology, "_embed_texts", fake_embed)
        monkeypatch.setattr(ontology_store, "_model_name", lambda: "test-model")
        seen.clear()
        release = ontology_store.publish(
            ontology_db, force=True, strict_vectors=True)

        assert release["status"] == "projected"
        assert release["vector_status"] == "ok"
        ready = ontology_db.query(KgSkillConcept).filter(
            KgSkillConcept.embedding_state == "ready").all()
        assert len(ready) == len(seed_data.SKILL_CONCEPTS)
        assert all(r.embedding_model == "test-model" for r in ready)
        concept_calls = [
            p for c, p in seen
            if "IndustrySkillConcept" in c and "n.embedding=$embedding" in c]
        assert concept_calls
        assert concept_calls[0]["embedding"] == [1.0, 0.0, 0.0]


# ═══════════════════════════ 模块 3：向量对齐 ═══════════════════════════


class TestAlignment:
    """向量对齐的门控逻辑。

    用「替身概念集 + 替身向量」驱动，不依赖图库：`resolve_texts` 的判定是纯函数，
    把「读概念」(`load_concept_embeddings`) 与「算向量」(`_embed_texts`) 两步分别
    替掉就能精确控制相似度，也不必往真库里写测试向量。
    """

    CONCEPTS = [
        {"id": "c-springboot", "name": "SpringBoot框架开发", "category": "后端开发",
         "embedding": [1.0, 0.0, 0.0, 0.0, 0.0]},
        {"id": "c-robot", "name": "工业机器人编程", "category": "智能制造",
         "embedding": [0.0, 1.0, 0.0, 0.0, 0.0]},
        {"id": "c-default", "name": "程序设计基础", "category": "编程基础",
         "embedding": [0.0, 0.0, 1.0, 0.0, 0.0]},
    ]

    def _stub_concepts(self, monkeypatch) -> None:
        monkeypatch.setattr(ontology, "load_concept_embeddings",
                            lambda tenant_id: list(self.CONCEPTS))

    def test_exact_fallback_match(self, monkeypatch):
        """无向量服务：规范化精确匹配命中（相似度 1.0），不猜近似。"""
        self._stub_concepts(monkeypatch)
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        results = ontology.resolve_texts(["SpringBoot框架开发"], tenant_id=TEST_TENANT)
        assert results[0].matched and results[0].similarity == 1.0
        assert results[0].concept_name == "SpringBoot框架开发"
        # 模糊但不等值的文本不命中（宁缺毋滥）
        weak = ontology.resolve_texts(["Spring全家桶快速上手"], tenant_id=TEST_TENANT)
        assert not weak[0].matched
        # 降级必须可见：以前这条链路完全静默，任务结果里看不出对齐已经退化
        assert weak[0].degraded
        assert "向量服务不可用" in weak[0].degrade_reason
        pending = ontology.pending_candidates(weak)
        assert pending and "向量服务不可用" in pending[0]["degrade_reason"]

    def test_empty_concept_layer_is_visible_as_degraded(self, monkeypatch):
        """静态概念库为空：整批标记降级，而不是静默返回「零命中」。"""
        monkeypatch.setattr(ontology, "load_concept_embeddings",
                            lambda tenant_id=None: [])
        results = ontology.resolve_texts(["任意知识点"], tenant_id=TEST_TENANT)
        assert not results[0].matched and results[0].degraded
        assert "概念库为空" in results[0].degrade_reason

    def test_concepts_without_vectors_are_degraded(self, monkeypatch):
        """概念在、向量不在：similarity 恒为 0，必须说清原因而不是报「未达阈值」。"""
        monkeypatch.setattr(
            ontology, "load_concept_embeddings",
            lambda tenant_id=None: [
                {"id": "c-x", "name": "概念X", "category": "x", "embedding": None}])
        called = {"n": 0}

        def fake_embed(texts):
            called["n"] += 1
            return [[1.0]]

        monkeypatch.setattr(ontology, "_embed_texts", fake_embed)
        results = ontology.resolve_texts(["任意知识点"], tenant_id=TEST_TENANT)
        assert results[0].degraded
        assert "没有向量" in results[0].degrade_reason
        assert called["n"] == 0, "概念没有向量时不该白打一次向量服务"

    def test_cosine_threshold(self):
        assert ontology.cosine([1, 0], [1, 0]) == pytest.approx(1.0)
        assert ontology.cosine([1, 0], [0, 1]) == pytest.approx(0.0)
        assert ontology.cosine([], []) == 0.0

    def test_embedding_similarity_gate(self, monkeypatch):
        """有向量服务时：>= 阈值命中、低于阈值不命中。阈值由配置定（见标定脚本）。"""
        self._stub_concepts(monkeypatch)

        # 概念只占前 3 维，查询的「噪声」丢到第 5 维（没有概念用它），这样「低于阈值」
        # 的相似度不会被别的概念意外抬高 —— 旧版把噪声放第 4 维、而 default 概念正好
        # 占那一维，阈值一降到 0.70 就凭空命中 0.8。
        above = settings.KGRAPH_ALIGN_THRESHOLD + 0.10
        below = settings.KGRAPH_ALIGN_THRESHOLD - 0.15

        def tilt(dim: int, cos_value: float) -> list[float]:
            vec = [0.0] * 5
            vec[dim] = cos_value
            vec[4] = (1 - cos_value**2) ** 0.5
            return vec

        def fake_embed(texts):
            out = []
            for text in texts:
                lowered = text.lower().replace(" ", "")
                if "企业级" in text:
                    out.append(tilt(0, above))            # 与 SpringBoot 概念 cos == above
                elif "springboot" in lowered:
                    out.append([1.0, 0.0, 0.0, 0.0, 0.0])  # 与同名概念同向
                elif "机器人" in text and "入门" in text:
                    out.append(tilt(1, below))            # 与机器人概念 cos == below
                else:
                    out.append([0.0, 0.0, 0.0, 0.0, 1.0])  # 与所有概念正交
            return out

        monkeypatch.setattr(ontology, "_embed_texts", fake_embed)
        results = ontology.resolve_texts(
            ["SpringBoot 框架开发", "spring boot 企业级开发实战",
             "工业机器人示教编程入门"], tenant_id=TEST_TENANT)
        assert results[0].matched
        assert results[1].matched
        assert results[1].similarity >= settings.KGRAPH_ALIGN_THRESHOLD
        assert not results[2].matched
        # 未达阈值是正常结果（不算降级），但原因要能解释命中率为什么低
        assert not results[2].degraded
        assert "未达阈值" in results[2].degrade_reason
        assert results[2].candidates


# ══════════════ 模块 3.5：概念向量自检（静默失效的可观测化） ══════════════
#
# 背景：换了本地向量模型 / 改了 LOCAL_EMBEDDING_API_BASE 之后，存量概念向量与查询
# 向量不再同源，但**维度都是 1024** —— 校验通过、接口全 200，只是相似度变成噪声、
# 对齐命中率暴跌、RESOLVED_TO 大面积缺失。没有任何地方会报错，所以必须主动体检。
# 这些用例全部用替身（不写真库）：绝不往真实概念节点上写测试向量。


class TestConceptVectorHealth:
    def _stub(self, monkeypatch, stored, fresh) -> None:
        """把「读存量向量」与「现算向量」两步分别替掉，精确控制余弦。"""
        monkeypatch.setattr(ontology, "load_concept_embeddings",
                            lambda tenant_id=None: list(stored))
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: fresh)

    def test_same_space_reports_ok(self, monkeypatch):
        """存量与现算同向：status=ok，余弦 1.0。"""
        self._stub(monkeypatch,
                   [{"id": "c1", "name": "面向对象编程", "embedding": [1.0, 0.0]}],
                   [[1.0, 0.0]])
        report = ontology.concept_vector_health(refresh=True)
        assert report["status"] == "ok"
        assert report["checked"] == 1
        assert report["min_cosine"] == 1.0

    def test_different_space_reports_stale(self, monkeypatch):
        """存量是旧模型、现算是新模型（同维度、余弦 0）：必须报 stale 并给出重算指引。"""
        self._stub(monkeypatch,
                   [{"id": "c1", "name": "面向对象编程", "embedding": [1.0, 0.0]}],
                   [[0.0, 1.0]])
        report = ontology.concept_vector_health(refresh=True)
        assert report["status"] == "stale"
        assert report["min_cosine"] == 0.0
        assert "force" in report["detail"]  # 指引里要能看出该怎么修

    def test_no_concept_vector_reports_empty(self, monkeypatch):
        """图里一个带向量的概念都没有：报 empty（对齐必然退化成精确名称匹配）。"""
        self._stub(monkeypatch, [{"id": "c1", "name": "A", "embedding": None}], None)
        report = ontology.concept_vector_health(refresh=True)
        assert report["status"] == "empty"

    def test_embedding_service_down_reports_unavailable(self, monkeypatch):
        """有向量但现算失败（向量服务不可用）：报 unavailable，不抛异常。"""
        self._stub(monkeypatch,
                   [{"id": "c1", "name": "A", "embedding": [1.0, 0.0]}], None)
        report = ontology.concept_vector_health(refresh=True)
        assert report["status"] == "unavailable"

    def test_graph_failure_reports_unavailable(self, monkeypatch):
        """图库读挂了：体检降级，绝不让健康检查本身失败。"""

        def boom(tenant_id=None):
            raise RuntimeError("图库炸了")

        monkeypatch.setattr(ontology, "load_concept_embeddings", boom)
        report = ontology.concept_vector_health(refresh=True)
        assert report["status"] == "unavailable"

    def test_sample_is_evenly_spread(self, monkeypatch):
        """抽样要均匀：只取前 N 个的话，后段向量坏了就看不出来。"""
        stored = [{"id": f"c{i}", "name": f"概念{i}", "embedding": [1.0, 0.0]}
                  for i in range(10)]
        monkeypatch.setattr(ontology, "load_concept_embeddings",
                            lambda tenant_id=None: list(stored))
        seen: list[list[str]] = []

        def fake_embed(texts):
            seen.append(list(texts))
            return [[1.0, 0.0] for _ in texts]

        monkeypatch.setattr(ontology, "_embed_texts", fake_embed)
        ontology.concept_vector_health(sample_size=5, refresh=True)
        # 取的是首尾都在内的 5 个（0,2,4,6,8 这种等距抽样），不是前 5 个
        assert seen[0][0] == "概念0"
        assert seen[0][-1] == "概念9"

    def test_cache_avoids_repeated_probes(self, monkeypatch):
        """缓存生效：轮询健康检查不该每次都去打向量服务。"""
        calls = {"n": 0}

        def loader(tenant_id=None):
            calls["n"] += 1
            return [{"id": "c1", "name": "A", "embedding": [1.0, 0.0]}]

        monkeypatch.setattr(ontology, "load_concept_embeddings", loader)
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: [[1.0, 0.0]])
        ontology.concept_vector_health(refresh=True)
        first = calls["n"]
        ontology.concept_vector_health()
        ontology.concept_vector_health()
        assert calls["n"] == first

    def test_real_stored_concepts_are_same_space(self, graph):
        """真机：库里存量概念向量必须就是当前向量服务算的（否则对齐就是噪声）。

        向量服务不可用时 skip（离线环境不该因为这个用例变红）。
        """
        report = ontology.concept_vector_health(refresh=True)
        if report["status"] == "unavailable":
            pytest.skip(f"向量服务不可用：{report.get('detail')}")
        assert report["status"] == "ok", report
        assert report["checked"] >= 1
        assert report["min_cosine"] >= 0.95


# ═══════════════════════════ 模块 4：ETL 与写锁规范 ═════════════════════


def _sample_extraction():
    return ingestion.CourseExtraction(
        courses=[{"name": "Java程序设计", "course_code": "CS101", "credit": 4}],
        knowledge_points=[
            {"course": "Java程序设计", "name": "面向对象编程"},
            {"course": "Java程序设计", "name": "SpringBoot框架开发"},
        ],
        practicums=[{"course": "Java程序设计", "name": "电商后端实训",
                     "duration_hours": 32}],
        tools=[{"practicum": "电商后端实训", "name": "Spring Boot",
                "version": "3.x"}],
        prerequisites=[],
    )


def _aligned_points():
    from app.services.knowledge_graph.ontology import AlignmentResult

    return [
        AlignmentResult(text="面向对象编程", matched=False),
        AlignmentResult(text="SpringBoot框架开发", matched=True,
                        concept_id="concept-springboot",
                        concept_name="SpringBoot框架开发", similarity=0.95,
                        kp_node_id=f"kb{TEST_KB_ID}:kp:SpringBoot框架开发"),
    ]


class TestIngestion:
    def test_write_lock_spec_static_layer_match_only(self):
        """写锁规范的静态检查：ETL 的 Cypher 里静态层四类绝不出现在 MERGE 上。"""
        import inspect

        source = inspect.getsource(ingestion._ingest_neo4j)
        import re

        # 逐条 MERGE 语句抓出来：MERGE 目标不能是静态层节点
        static = {"IndustryStandard", "JobRole", "RequiredSkill",
                  "IndustrySkillConcept"}
        merges = re.findall(r"MERGE \((\w+):(\w+)", source)
        for var, label in merges:
            assert label not in static, f"静态层 {label} 被 MERGE（死锁风险）"
        # 静态层必须能出现在 MATCH 里（对齐建链的前提）
        assert "MATCH (c:IndustrySkillConcept" in source

    def test_etl_builds_dynamic_graph(self, graph, ontology_db, monkeypatch):
        """ETL 写进真图库后，用**应用侧读路径**（all_nodes / all_rels）验链路。"""
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        ontology.seed_ontology(ontology_db)
        counts = ingestion.ingest_extraction(
            tenant_id=TEST_TENANT, kb_id=TEST_KB_ID, task_id=TEST_TASK_ID,
            kb_name="软件技术专业",
            extraction=_sample_extraction(), alignments=_aligned_points())
        assert counts["nodes"] == 1 + 1 + 2 + 1 + 1  # 专业+课程+知识点+实训+工具
        assert counts["edges"] >= 5
        # tenant 1 的静态本体在，对齐才落得到概念上（换租户就没有概念可对齐）
        assert counts["aligned"] == 1

        nodes = graph.all_nodes(tenant_id=TEST_TENANT, limit=2000)
        rels = graph.all_rels(tenant_id=TEST_TENANT, limit=2000)
        names = {n["id"]: n.get("name") for n in nodes}
        prefix = f"kb{TEST_KB_ID}:"
        edges = {(r["source"], r["type"], r["target"]) for r in rels}

        # 链路：课程 -> 实训 -> 工具
        assert names.get(f"{prefix}course:Java程序设计") == "Java程序设计"
        assert names.get(f"{prefix}practicum:电商后端实训") == "电商后端实训"
        assert names.get(f"{prefix}tool:Spring Boot") == "Spring Boot"
        assert (f"CourseInstance:{prefix}course:Java程序设计", "PRACTICED_BY",
                f"PracticumProject:{prefix}practicum:电商后端实训") in edges
        # 桥梁：知识点 RESOLVED_TO 标准概念（跨到静态层）
        assert (f"KnowledgePoint:{prefix}kp:SpringBoot框架开发", "RESOLVED_TO",
                "IndustrySkillConcept:concept-springboot") in edges
        # 本任务写的节点都要带 task_id（任务级图谱接口靠它挑节点）
        mine = [n for n in nodes if n.get("task_id") == TEST_TASK_ID]
        assert len(mine) == counts["nodes"]

    def test_etl_idempotent_rerun(self, graph, ontology_db, monkeypatch):
        """同任务重跑：计数不变（provenance 清理 + MERGE 幂等）。"""
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        ontology.seed_ontology(ontology_db)
        args = dict(tenant_id=TEST_TENANT, kb_id=TEST_KB_ID,
                    task_id=TEST_TASK_ID, kb_name="软件技术专业",
                    extraction=_sample_extraction(), alignments=_aligned_points())
        first = ingestion.ingest_extraction(**args)
        second = ingestion.ingest_extraction(**args)
        assert first == second
        # 本任务的动态层节点数稳定（静态本体不参与统计，也不该被本用例改动）
        rows = graph.run(
            "MATCH (n {task_id: $task, tenant_id: $t}) RETURN count(n) AS c",
            task=TEST_TASK_ID, t=TEST_TENANT)
        assert rows[0]["c"] == first["nodes"]

    def test_multi_tenant_alignment_and_ingestion(self, graph, monkeypatch):
        """方案 B 核心验证：非 1 租户（如 tenant 998）的知识点能够跨层对齐并成功建立 RESOLVED_TO。"""
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        other_tenant = 998
        other_kb = 99998
        other_task = "kg-test-998"
        try:
            # 建立租户 998 的课程并对齐 SpringBoot 框架开发
            alignments = [
                ontology.AlignmentResult(
                    text="SpringBoot框架开发", matched=True,
                    concept_id="concept-springboot",
                    concept_name="SpringBoot框架开发", similarity=0.95,
                    kp_node_id=f"kb{other_kb}:kp:SpringBoot框架开发"),
            ]
            counts = ingestion.ingest_extraction(
                tenant_id=other_tenant, kb_id=other_kb, task_id=other_task,
                kb_name="计算机应用技术",
                extraction=ingestion.CourseExtraction(
                    courses=[{"name": "Web应用开发", "course_code": "CS201", "credit": 3}],
                    knowledge_points=[{"course": "Web应用开发", "name": "SpringBoot框架开发"}],
                    practicums=[], tools=[], prerequisites=[],
                ),
                alignments=alignments,
            )
            assert counts["aligned"] == 1

            # 验证真机数据库中，租户 998 的知识点成功连上了共享的静态概念节点
            rows = graph.run(
                "MATCH (k:KnowledgePoint {tenant_id: $t})-[r:RESOLVED_TO]->(c:IndustrySkillConcept {id: 'concept-springboot'}) "
                "RETURN k.name AS kp, r.tenant_id AS rel_tenant, c.name AS concept",
                t=other_tenant)
            assert len(rows) == 1
            assert rows[0]["kp"] == "SpringBoot框架开发"
            assert rows[0]["rel_tenant"] == other_tenant
            assert rows[0]["concept"] == "SpringBoot框架开发"

            # 验证 all_nodes 和 all_rels 能查出共享静态层
            nodes = graph.all_nodes(tenant_id=other_tenant, limit=2000)
            node_labels = {n["label"] for n in nodes}
            assert "IndustrySkillConcept" in node_labels
            assert "JobRole" in node_labels

            rels = graph.all_rels(tenant_id=other_tenant, limit=2000)
            rel_types = {r["type"] for r in rels}
            assert "RESOLVED_TO" in rel_types
            assert "QUALIFIES" in rel_types
        finally:
            # 清理测试租户数据
            graph.run(
                "MATCH (n {tenant_id: $t}) WHERE n.task_id = $task DETACH DELETE n",
                t=other_tenant, task=other_task)

    def test_extraction_cleanup_whitelists(self):
        payload = {
            "courses": [{"name": "数据结构", "course_code": "CS102"}],
            "knowledge_points": [
                {"course": "数据结构", "name": "二叉树"},
                {"course": "不存在的课", "name": "孤儿点"},   # 端点不在课程里
            ],
            "practicums": [{"course": "数据结构", "name": "刷题实训",
                            "duration_hours": "16"}],
            "tools": [
                {"practicum": "刷题实训", "name": "LeetCode", "version": ""},
                {"practicum": "不存在的实训", "name": "孤儿工具"},
            ],
            "prerequisites": [{"course": "数据结构", "next": "数据结构"}],  # 自环
        }
        cleaned = ingestion._clean_extraction(payload)
        assert [c["name"] for c in cleaned.courses] == ["数据结构"]
        assert len(cleaned.knowledge_points) == 1      # 孤儿点被清
        assert cleaned.practicums[0]["duration_hours"] == 16
        assert len(cleaned.tools) == 1                  # 孤儿工具被清
        assert cleaned.prerequisites == []              # 自环被清


# ═══════════════════════════ 模块 5：防御性推理 ══════════════════════════


def _seeded_graph(graph, monkeypatch):
    """造一次完整场景：静态本体（平台词表）+ 本任务动态层 + 学生基线。"""
    monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
    with _ontology_session() as db:
        ontology.seed_ontology(db)
    ingestion.ingest_extraction(
        tenant_id=TEST_TENANT, kb_id=TEST_KB_ID, task_id=TEST_TASK_ID,
        kb_name="软件技术专业",
        extraction=_sample_extraction(), alignments=_aligned_points())
    # 学生基线：已掌握 Linux（概念对齐存在），课程未覆盖 -> 检验基线并入。
    # student_no 是证据链的匹配键（见 reasoning._EVIDENCE_CYPHER）
    graph.run(
        "MERGE (s:Student {id: $id, tenant_id: $t}) "
        "SET s.name=$name, s.student_no=$no, s.task_id=$task",
        id=f"{TEST_NODE_PREFIX}stu-1", t=TEST_TENANT, name="张三",
        no="2023001", task=TEST_TASK_ID)
    graph.run(
        "MERGE (b:CompetencyBaseline {id: $id, tenant_id: $t}) "
        "SET b.mastered_skills=$skills, b.tir_score=$score, "
        "b.last_updated=$ts, b.task_id=$task",
        id=f"{TEST_NODE_PREFIX}base-1", t=TEST_TENANT,
        skills=["Linux操作系统"], score=0.62, ts="2026-09", task=TEST_TASK_ID)
    graph.run(
        "MATCH (s:Student {id: $sid, tenant_id: $t}) "
        "MATCH (b:CompetencyBaseline {id: $bid, tenant_id: $t}) "
        "MERGE (s)-[r:CURRENT_COMPETENCY]->(b) "
        "SET r.tenant_id=$t, r.task_id=$task",
        sid=f"{TEST_NODE_PREFIX}stu-1", bid=f"{TEST_NODE_PREFIX}base-1",
        t=TEST_TENANT, task=TEST_TASK_ID)


class TestReasoning:
    def test_ontology_coverage_missing_is_explicit(self):
        """空 gap 的两种含义必须能区分：真的都覆盖 / 岗位根本没收录。"""
        assert reasoning.ontology_coverage_missing([])
        assert reasoning.ontology_coverage_missing([{"required": []}])
        # 岗位收录了技能，但技能没对齐到概念 → 同样无法做差距计算
        assert reasoning.ontology_coverage_missing(
            [{"required": [{"skill": "Java", "concept": None}]}])
        assert not reasoning.ontology_coverage_missing(
            [{"required": [{"skill": "Java", "concept": "Java编程"}]}])
        gap = reasoning.compute_gap([{"required": []}], [])
        assert gap["gap_concepts"] == []
        assert gap["no_ontology_coverage"] is True

    def test_defensive_chain_no_practicum_no_align(self, graph, monkeypatch):
        """缺实训、缺对齐、无该学生的场景：证据链不断裂，缺失项为空不抛。"""
        _seeded_graph(graph, monkeypatch)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=TEST_TENANT, question="我还差什么技能？",
            course_names=["Java程序设计", "图论"],  # 第二门课图里没有
            target_job_role="Java 后端", kb_ids=[TEST_KB_ID]))
        coverage = result["evidence"]["course_coverage"]
        assert coverage[0]["found"] and coverage[0]["practicums"]  # 有实训
        assert coverage[1]["found"] is False  # 不存在的课：不炸、标记未找到
        # 面向不存在的岗位：证据为空列表，仍正常返回，并明确标记「岗位未收录」
        result2 = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=TEST_TENANT, question="x", course_names=[],
            target_job_role="厨师", kb_ids=[TEST_KB_ID]))
        assert result2["evidence"]["role_evidence"] == []
        assert result2["no_ontology_coverage"] is True
        assert result2["evidence"]["gap_analysis"]["no_ontology_coverage"] is True
        assert result2["evidence"]["gap_analysis"]["gap_concepts"] == []

    def test_kb_visibility_scopes_course_coverage(self, graph, monkeypatch):
        """**不可见的知识库，其课程一条都不返回**（本次修复的核心）。

        图谱节点上只有 tenant_id、没有 visibility/owner/scope，所以「可见范围」
        只能按节点 id 里的来源库（`kb{kb_id}:...`）剪。不剪的话，同租户任何人
        报一个课程名就能读到别人 PRIVATE / 别人组织 SCOPE 的库里的课程与知识点。
        """
        _seeded_graph(graph, monkeypatch)
        # 可见集合为空 / 只含别的库：这门课在图里存在，但读不到
        for kb_ids in ([], [TEST_KB_ID + 1]):
            result = asyncio.run(reasoning.gap_analysis(
                None, tenant_id=TEST_TENANT, question="x",
                course_names=["Java程序设计"], target_job_role="Java 后端",
                kb_ids=kb_ids))
            entry = result["evidence"]["course_coverage"][0]
            assert entry["found"] is False, f"kb_ids={kb_ids} 时不该读到课程"
            assert entry["knowledge_points"] == [] and entry["practicums"] == []
        # 岗位标准是静态本体（全平台共享）：即使一个库都不可见，也照常召回
        assert result["evidence"]["role_evidence"], "静态岗位标准不该被可见范围剪掉"
        # 在可见集合里 → 照常读到
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=TEST_TENANT, question="x",
            course_names=["Java程序设计"], target_job_role="Java 后端",
            kb_ids=[TEST_KB_ID]))
        assert result["evidence"]["course_coverage"][0]["found"] is True

    def test_gap_analysis_math(self, graph, monkeypatch):
        """Gap = 岗位要求概念 - (课程覆盖 ∪ 基线已掌握)。"""
        _seeded_graph(graph, monkeypatch)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=TEST_TENANT, question="差距分析",
            course_names=["Java程序设计"], target_job_role="Java 后端",
            student_no="2023001", kb_ids=[TEST_KB_ID]))
        gap = result["evidence"]["gap_analysis"]
        covered = set(gap["covered_concepts"])
        # 课程对齐了 SpringBoot，基线给了 Linux —— 都不算差距
        assert "SpringBoot框架开发" in covered
        assert "Linux操作系统" in covered
        gap_names = {item["concept"] for item in gap["gap_concepts"]}
        assert "SpringBoot框架开发" not in gap_names
        assert "Linux操作系统" not in gap_names
        # 岗位确有硬技能差距（如 Vue 前端）
        assert gap_names, "应存在差距项"
        assert gap["no_ontology_coverage"] is False
        assert result["no_ontology_coverage"] is False
        # 基线信息进入了证据链
        baseline = result["evidence"]["role_evidence"][0]["baseline"]
        assert baseline and baseline["tir_score"] == 0.62

    def test_llm_degraded_without_model(self, graph, monkeypatch):
        """无可用 LLM：degraded=true、answer=None、接口语义完整。"""
        _seeded_graph(graph, monkeypatch)

        def no_model(db, *a, **kw):
            raise RuntimeError("模型中心里没有可用的大语言模型")

        from app.services import rag_chat_service

        monkeypatch.setattr(rag_chat_service, "resolve_chat_llm", no_model)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=TEST_TENANT, question="x",
            course_names=["Java程序设计"], target_job_role="Java 后端",
            kb_ids=[TEST_KB_ID]))
        assert result["degraded"] and result["answer"] is None
        assert result["evidence"]["gap_analysis"]["gap_concepts"]

    def test_llm_answer_generated(self, graph, monkeypatch):
        """有 LLM：四段式回答生成（stub 模型）。"""
        _seeded_graph(graph, monkeypatch)
        from app.core.workflow_engine.executors import llm as wf_llm
        from app.core.workflow_engine.executors.llm import LlmConfig

        monkeypatch.setattr(
            "app.services.rag_chat_service.resolve_chat_llm",
            lambda db, *a, **kw: LlmConfig("zhipu", "glm-4", "https://x", "k"))

        async def fake_chat(cfg, messages, **kw):
            return "【已有基线】…【技能差距】…【工具脱节】…【弥补方案】…", None, "stop"

        monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=TEST_TENANT, question="我还差什么技能？",
            course_names=["Java程序设计"], target_job_role="Java 后端",
            student_no="2023001", kb_ids=[TEST_KB_ID]))
        assert not result["degraded"]
        assert "技能差距" in result["answer"]
        assert result["model"] == "glm-4"

    def test_direct_skill_concept_mapping_has_precedence(self, graph,
                                                        monkeypatch):
        """有直接映射的技能按技能取概念，不再把整个标准的概念都算成要求。"""
        _seeded_graph(graph, monkeypatch)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=TEST_TENANT, question="差距分析",
            course_names=[], target_job_role="Java 后端", kb_ids=[]))
        required = result["evidence"]["role_evidence"][0]["required"]
        by_skill: dict[str, set[str]] = {}
        for item in required:
            by_skill.setdefault(item["skill"], set()).add(item["concept"])

        # 直接映射的两个概念都进证据
        assert by_skill["程序调试与单元测试"] == {"程序调试", "单元测试"}
        # 标准级回退会带回 JavaWeb 标准的全部概念，这里必须只有直接映射的那条
        assert by_skill["Spring Boot 后端框架应用开发"] == {"SpringBoot框架开发"}

    def test_evidence_cypher_skips_deprecated_standard(self, graph):
        """标准状态非 published 时整条跳过；改回 published 后恢复参与。"""
        tenant = 998
        prefix = "t998:depcheck:"

        def seed(status: str) -> None:
            graph.run("MATCH (n) WHERE n.id STARTS WITH $p DETACH DELETE n",
                      p=prefix)
            graph.run(
                "MERGE (r:JobRole {id: $id, tenant_id: $t}) "
                "SET r.name=$name, r.level='L2'",
                id=f"{prefix}role", t=tenant, name="废弃标准验证岗位")
            graph.run(
                "MERGE (s:RequiredSkill {id: $id, tenant_id: $t}) "
                "SET s.name=$name, s.competency_level='L2'",
                id=f"{prefix}skill", t=tenant, name="废弃标准验证技能")
            graph.run(
                "MERGE (st:IndustryStandard {id: $id, tenant_id: $t}) "
                "SET st.name=$name, st.status=$status",
                id=f"{prefix}std", t=tenant, name="废弃标准验证标准",
                status=status)
            graph.run(
                "MERGE (c:IndustrySkillConcept {id: $id, tenant_id: $t}) "
                "SET c.name=$name",
                id=f"{prefix}concept", t=tenant, name="废弃标准验证概念")
            graph.run(
                "MATCH (s:RequiredSkill {id: $sid}), (r:JobRole {id: $rid}) "
                "MERGE (s)-[q:QUALIFIES]->(r) SET q.tenant_id=$t",
                sid=f"{prefix}skill", rid=f"{prefix}role", t=tenant)
            graph.run(
                "MATCH (st:IndustryStandard {id: $stid}), "
                "(s:RequiredSkill {id: $sid}) "
                "MERGE (st)-[m:MANDATES]->(s) SET m.tenant_id=$t",
                stid=f"{prefix}std", sid=f"{prefix}skill", t=tenant)
            graph.run(
                "MATCH (c:IndustrySkillConcept {id: $cid}), "
                "(st:IndustryStandard {id: $stid}) "
                "MERGE (c)-[a:ALIGNS_WITH]->(st) SET a.tenant_id=$t",
                cid=f"{prefix}concept", stid=f"{prefix}std", t=tenant)

        def required(role: str) -> list[dict]:
            result = asyncio.run(reasoning.gap_analysis(
                None, tenant_id=tenant, question="x", course_names=[],
                target_job_role=role, kb_ids=[]))
            return result["evidence"]["role_evidence"][0]["required"]

        try:
            seed("deprecated")
            assert required("废弃标准验证岗位") == []

            seed("published")
            items = required("废弃标准验证岗位")
            assert {item["concept"] for item in items} == {"废弃标准验证概念"}
        finally:
            graph.run("MATCH (n) WHERE n.id STARTS WITH $p DETACH DELETE n",
                      p=prefix)

    def test_multi_tenant_gap_analysis(self, graph, monkeypatch):
        """方案 B 核心验证：非 1 租户执行差距分析，能正常召回全局共享的目标岗位标准技能。"""
        _seeded_graph(graph, monkeypatch)
        other_tenant = 998
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=other_tenant, question="差距分析",
            course_names=[], target_job_role="Java 后端开发工程师",
            kb_ids=[]))
        role_evidence = result["evidence"]["role_evidence"]
        assert len(role_evidence) > 0, "其他租户也应能召回共享岗位"
        assert role_evidence[0]["job_role"] == "Java 后端开发工程师"
        assert len(role_evidence[0]["required"]) > 0, "岗位应包含标准必备技能"


# ═══════════════════ 真实 Neo4j（可选，TEST_NEO4J_URI） ══════════════════


class TestRealNeo4j:
    def test_constraints_and_write_lock_on_real_db(self, tmp_path, monkeypatch):
        import os

        uri = os.environ.get("TEST_NEO4J_URI", "bolt://106.75.245.188:7687")
        password = os.environ.get("TEST_NEO4J_PASSWORD", "123456@bkl")
        from app.services.knowledge_graph.store import Neo4jGraph, GraphUnavailable

        try:
            graph = Neo4jGraph(uri=uri, user="neo4j", password=password)
        except GraphUnavailable as exc:
            pytest.skip(f"测试 Neo4j 不可达：{exc}")

        test_tenant = 991
        try:
            graph.init_constraints()
            # 写锁规范的真实验证：静态层 MATCH + 动态层 MERGE 原样跑一遍
            graph.run(
                "MERGE (p:ProgramMajor {id: $id, tenant_id: $t}) SET p.name=$name",
                id="kb999:program", t=test_tenant, name="写锁验证专业")
            graph.run(
                "MERGE (c:CourseInstance {id: $id, tenant_id: $t}) SET c.name=$name",
                id="kb999:course:验证课", t=test_tenant, name="验证课")
            graph.run(
                "MATCH (p:ProgramMajor {id: $pid, tenant_id: $t}) "
                "MATCH (c:CourseInstance {id: $cid, tenant_id: $t}) "
                "MERGE (p)-[r:HAS_COURSE]->(c) SET r.task_id=$task",
                pid="kb999:program", cid="kb999:course:验证课",
                t=test_tenant, task="kg-lock-test")
            rows = graph.run(
                "MATCH (p:ProgramMajor {tenant_id: $t})-[:HAS_COURSE]->(c) "
                "RETURN c.name AS name", t=test_tenant)
            assert rows and rows[0]["name"] == "验证课"
        finally:
            graph.run(
                "MATCH (n) WHERE n.tenant_id = $t DETACH DELETE n", t=test_tenant)
            graph.close()


# ═════════ 真 Neo4j 回归：写入必须能被「带租户过滤」的读路径读回来 ═════════
#
# 背景（2026-10-08 测评）：Neo4j 路径曾漏写两个属性，而 Mock 路径是对的 ——
#   1. 关系上没写 tenant_id → `all_rels` 按 r.tenant_id 过滤，边「写得进读不出」，
#      实测「库里有 410 条关系，接口返回 0 条」，前端只能看到孤立的点；
#   2. 节点上没写 task_id → 任务级图谱接口按 n.task_id 挑节点，一个都挑不出来。
# 只跑 Mock 的用例永远发现不了这两条，所以这里必须在真 Neo4j 上、且**走应用侧
# 的读路径**（all_nodes / all_rels，而不是原生 Cypher）来验。


class TestRealNeo4jReadPaths:
    """真 Neo4j：写入的节点与关系都要能被 all_nodes / all_rels 读回来。"""

    TENANT = 993
    KB_ID = 993
    # 静态本体是全平台共享的一份（方案 B：唯一约束建在 `id` 上、不含 tenant_id，
    # 任何租户触发 seed 都是幂等 MERGE，不再有第二个租户灌不进去的问题）。
    # 这里仍固定用一个「本体作者」租户来灌静态层，只是为了给静态节点一个确定的
    # tenant_id 溯源值（节点上的 tenant_id 只是「谁先灌的」，不参与过滤）。
    ONTOLOGY_TENANT = 1

    @pytest.fixture
    def neo4j_graph(self):
        import os

        from app.services.knowledge_graph.store import GraphUnavailable, Neo4jGraph

        uri = os.environ.get("TEST_NEO4J_URI", "bolt://106.75.245.188:7687")
        password = os.environ.get("TEST_NEO4J_PASSWORD", "123456@bkl")
        try:
            graph = Neo4jGraph(uri=uri, user="neo4j", password=password)
        except GraphUnavailable as exc:
            pytest.skip(f"测试 Neo4j 不可达：{exc}")
        try:
            yield graph
        finally:
            graph.run(
                "MATCH (n {tenant_id: $t}) DETACH DELETE n", t=self.TENANT)
            graph.close()

    def _seed_static(self, graph, monkeypatch):
        """把平台词表投影到本夹具的 Neo4j（DB 权威源 + publish 投影）。"""
        monkeypatch.setattr(ontology, "get_graph", lambda: graph)
        with _ontology_session() as db:
            return ontology.seed_ontology(db)

    def _ingest(self, graph, *, tenant_id=None, alignments=None,
                task_id="kg-readpath-test"):
        tenant_id = self.TENANT if tenant_id is None else tenant_id
        key = ingestion._ids(self.KB_ID)
        counts = {"nodes": 0, "edges": 0, "aligned": 0}
        ingestion._ingest_neo4j(
            graph, tenant_id, self.KB_ID, task_id, "读路径验证专业",
            _sample_extraction(), alignments or [], key, counts)
        return counts

    def test_ingested_nodes_and_edges_are_readable_through_tenant_filter(
        self, neo4j_graph
    ):
        counts = self._ingest(neo4j_graph)

        nodes = neo4j_graph.all_nodes(tenant_id=self.TENANT, limit=2000)
        rels = neo4j_graph.all_rels(tenant_id=self.TENANT, limit=2000)

        # ⚠️ 方案 B：静态本体层（权威标准）全平台共享，读路径对本租户一并放行 ——
        # 所以校验「写进去读得回来」之前必须先把静态层摘掉，只数本租户的动态层
        # （不然这里数出来的是 `本租户动态层 + 全平台静态层`，与 counts 永远对不上）。
        own_nodes = [n for n in nodes if n["label"] not in kg_schema.STATIC_LABELS]
        own_rels = [r for r in rels if r["type"] not in kg_schema.STATIC_RELATIONSHIPS]

        assert len(own_nodes) == counts["nodes"], (
            "节点写进去却读不出来：检查 _ingest_neo4j 是否给节点 SET 了 tenant_id")
        assert len(own_rels) == counts["edges"], (
            "关系写进去却读不出来：检查 _ingest_neo4j 是否给关系 SET 了 tenant_id")

        # 边两端都要落在读得到的节点集合里，否则前端画不出线。
        # 这里刻意用**未过滤**的 nodes/rels：前端拿到的就是这一份，端点缺失是它静默
        # 丢边的原因，静态层的边（ALIGNS_WITH 等）也必须自洽。
        ids = {f"{n['label']}:{n['id']}" for n in nodes}
        for rel in rels:
            assert rel["source"] in ids and rel["target"] in ids, (
                f"边 {rel['type']} 的端点不在节点集合里：{rel['source']} -> {rel['target']}")

        # 任务级图谱接口按 n.task_id 挑节点，缺这个属性就一个都选不出来
        tagged = [n for n in nodes if n.get("task_id") == "kg-readpath-test"]
        assert len(tagged) == counts["nodes"], (
            "节点缺 task_id：任务级图谱接口（GET .../import-tasks/{task}/graph）"
            "会返回空图")

    def test_shared_static_layer_is_visible_to_every_tenant(
        self, neo4j_graph, monkeypatch
    ):
        """方案 B 正向断言：本租户从没灌过本体，读路径也要能看到全平台共享的静态层。

        这是「租户 2 起整条推理链第一跳就断」的直接回归防线：以前静态层按
        `n.tenant_id` 过滤，本体只灌在第一个租户上，别的租户一个概念都读不到。
        """
        # 平台词表（tenant_id=0）先投影一次，本租户并非它的作者
        self._seed_static(neo4j_graph, monkeypatch)
        self._ingest(neo4j_graph)

        nodes = neo4j_graph.all_nodes(tenant_id=self.TENANT, limit=2000)
        rels = neo4j_graph.all_rels(tenant_id=self.TENANT, limit=2000)

        assert {n["label"] for n in nodes} >= set(kg_schema.STATIC_LABELS), (
            "本租户读不到共享静态层：跨层对齐（RESOLVED_TO）与差距分析会整条断掉")
        assert {r["type"] for r in rels} >= set(kg_schema.STATIC_RELATIONSHIPS), (
            "本租户读不到共享静态层的关系：标准因果链（标准->技能->岗位）遍历不出来")

    def test_ontology_relations_carry_tenant_id(self, neo4j_graph, monkeypatch):
        """本体关系必须带 tenant_id，否则带租户过滤的读取一条都看不到。"""
        counts = self._seed_static(neo4j_graph, monkeypatch)
        assert counts["skill_role_links"] > 0

        # 只查本体这三类关系：图里可能还有别的任务留下的内容关系，
        # 它们由 test_ingested_nodes_and_edges_... 用独立租户自己覆盖
        missing = neo4j_graph.run(
            "MATCH ()-[r]->() WHERE r.tenant_id IS NULL "
            "AND type(r) IN ['MANDATES', 'QUALIFIES', 'ALIGNS_WITH'] "
            "RETURN count(r) AS c"
        )[0]["c"]
        assert missing == 0, (
            f"还有 {missing} 条本体关系没有 tenant_id：带租户过滤的读取会漏掉它们")

        rels = neo4j_graph.all_rels(tenant_id=self.ONTOLOGY_TENANT, limit=100000)
        assert {"MANDATES", "QUALIFIES", "ALIGNS_WITH"} <= {r["type"] for r in rels}

    def test_resolved_to_bridge_is_readable(self, neo4j_graph, monkeypatch):
        """对齐桥梁（RESOLVED_TO）指向静态概念，也必须能被读路径看到。"""
        self._seed_static(neo4j_graph, monkeypatch)
        concept_id = seed_data.SKILL_CONCEPTS[0]["id"]
        concept_name = seed_data.SKILL_CONCEPTS[0]["name"]

        from app.services.knowledge_graph.ontology import AlignmentResult

        alignments = [
            AlignmentResult(text="面向对象编程", matched=False),
            AlignmentResult(
                text="SpringBoot框架开发", matched=True, concept_id=concept_id,
                concept_name=concept_name, similarity=0.95,
                kp_node_id=f"kb{self.KB_ID}:kp:SpringBoot框架开发"),
        ]
        task_id = "kg-readpath-bridge-test"
        try:
            counts = self._ingest(
                neo4j_graph, tenant_id=self.ONTOLOGY_TENANT,
                alignments=alignments, task_id=task_id)
            assert counts["aligned"] == 1

            rels = neo4j_graph.all_rels(
                tenant_id=self.ONTOLOGY_TENANT, limit=100000)
            bridges = [r for r in rels
                       if r["type"] == "RESOLVED_TO" and r.get("task_id") == task_id]
            assert len(bridges) == 1, (
                "RESOLVED_TO 写进去却读不出来：检查对齐关系的 tenant_id")
            assert bridges[0]["target"].endswith(concept_id)
        finally:
            # 只清本次用例写进去的内容（按 provenance），本体原样保留
            neo4j_graph.delete_rels_by_provenance(task_id=task_id)


class TestTaskGraphEndpoint:
    """任务级图谱接口：每条边的两端都必须出现在 nodes 里。

    背景（2026-10-08）：对齐关系 RESOLVED_TO 指向的是静态本体概念，而本体节点
    不带 task_id（写入时只 MATCH 不 SET）。接口原先只按 `n.task_id == task_id`
    挑节点，这几条边的 target 就落在 nodes 之外 —— 前端 ReactFlow 对端点缺失的边
    **静默丢弃**，表现是「标题写着 N 条关系，画布上只画出 N-3 条」，
    「对标标准概念」这一层永远看不到。
    """

    TASK_ID = TEST_TASK_ID

    def _build_client(self, monkeypatch):
        from types import SimpleNamespace

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from app.api.deps import (
            get_current_active_user,
            get_db,
            get_permission_context,
        )
        from app.api.v1.endpoints import knowledge as knowledge_router
        from app.db.base_class import Base
        from app.models.import_task import KnowledgeImportTask
        from app.models.knowledge import KnowledgeBase
        from app.models.user import User
        from app.services import permission_service
        from app.services.knowledge_graph.ontology import AlignmentResult

        engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False},
            poolclass=StaticPool)
        SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
        import app.models.base  # noqa: F401
        Base.metadata.create_all(bind=engine)

        # 图数据灌进真 Neo4j（与用例里的 graph 夹具同一台库；kb_id 用测试专用值，
        # 夹具结束时会按 kb 前缀 / task_id 回收）
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        with SessionFactory() as seed_db:
            ontology.seed_ontology(seed_db)
        concept = seed_data.SKILL_CONCEPTS[0]
        ingestion.ingest_extraction(
            tenant_id=TEST_TENANT, kb_id=TEST_KB_ID, task_id=self.TASK_ID,
            kb_name="软件技术专业",
            extraction=_sample_extraction(),
            alignments=[AlignmentResult(
                text="SpringBoot框架开发", matched=True,
                concept_id=concept["id"], concept_name=concept["name"],
                similarity=0.95,
                kp_node_id=f"kb{TEST_KB_ID}:kp:SpringBoot框架开发")],
        )

        with SessionFactory() as db:
            db.add(User(id=1, username="alice", hashed_password="x",
                        tenant_id=TEST_TENANT))
            db.add(KnowledgeBase(id=TEST_KB_ID, name="软件技术", description="d",
                                 tenant_id=TEST_TENANT,
                                 visibility="PUBLIC_TENANT", owner_id=1))
            db.add(KnowledgeImportTask(
                task_id=self.TASK_ID, batch_id="b1", kb_id=TEST_KB_ID,
                filename="课程大纲.md", config="{}", image_paths_json="[]",
                status="success", result_json=(
                    '{"kg": {"status": "built", "node_count": 5,'
                    ' "edge_count": 5, "model": "test-model"}}'),
                tenant_id=TEST_TENANT, owner_id=1))
            db.commit()

        def override_db():
            db = SessionFactory()
            try:
                yield db
            finally:
                db.close()

        def override_user():
            return SimpleNamespace(id=1, is_active=True, is_superuser=False,
                                   tenant_id=TEST_TENANT, username="alice")

        def override_ctx():
            with SessionFactory() as db:
                return permission_service.resolve_permission_context(
                    db, db.get(User, 1))

        app = FastAPI()
        app.include_router(knowledge_router.router)
        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_active_user] = override_user
        app.dependency_overrides[get_permission_context] = override_ctx
        return TestClient(app)

    def test_no_edge_has_missing_endpoint(self, graph, monkeypatch):
        client = self._build_client(monkeypatch)
        resp = client.get(
            f"/knowledge/{TEST_KB_ID}/import-tasks/{self.TASK_ID}/graph")
        assert resp.status_code == 200, resp.text
        body = resp.json()

        uids = {n["uid"] for n in body["nodes"]}
        assert body["edges"], "用例本身没造出关系，测试无意义"
        dangling = [e for e in body["edges"]
                    if e["source"] not in uids or e["target"] not in uids]
        assert not dangling, (
            f"有 {len(dangling)} 条边的端点不在 nodes 里，前端会静默丢弃："
            f"{[(e['type'], e['target']) for e in dangling][:3]}")

    def test_kb_graph_endpoint_only_includes_referenced_concepts(
        self, graph, monkeypatch
    ):
        """整库接口只补「被本库关系引用到」的本体概念。

        以前是无条件把全部 129 个概念塞进来 —— 一个还没导入过资料的库打开图谱，
        看到的是一堵孤点墙（129 个没有连线的概念），像是坏了。
        """
        client = self._build_client(monkeypatch)
        body = client.get(f"/knowledge/{TEST_KB_ID}/graph").json()

        labels = {n["label"] for n in body["nodes"]}
        assert "KnowledgePoint" in labels and "CourseInstance" in labels
        concepts = [n["name"] for n in body["nodes"]
                    if n["label"] == "IndustrySkillConcept"]
        # 只对齐到 1 个概念，其余 128 个不该出现
        assert len(concepts) <= 1, f"把无关概念也塞进来了：{concepts}"
        # 端点完整性：前端对端点缺失的边会静默丢弃
        uids = {n["uid"] for n in body["nodes"]}
        assert body["edges"], "用例本身没造出关系，测试无意义"
        assert all(e["source"] in uids and e["target"] in uids
                   for e in body["edges"])

    def test_aligned_concept_is_included(self, graph, monkeypatch):
        """对齐到的静态概念要一起返回，否则 RESOLVED_TO 在画布上画不出来。"""
        client = self._build_client(monkeypatch)
        body = client.get(
            f"/knowledge/{TEST_KB_ID}/import-tasks/{self.TASK_ID}/graph").json()

        labels = {n["label"] for n in body["nodes"]}
        assert "IndustrySkillConcept" in labels, (
            "接口没有把对齐到的本体概念带进 nodes")
        resolved = [e for e in body["edges"] if e["type"] == "RESOLVED_TO"]
        assert resolved, "用例本身没有对齐关系"


class TestKgraphHealthEndpoint:
    """`GET /kgraph/health` 要带上概念向量自检 —— 这是「静默失效」唯一的可见窗口。"""

    def _client(self, monkeypatch, *, graph_ok: bool = True, superuser: bool = True):
        from types import SimpleNamespace

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.deps import get_current_active_user, get_current_superuser
        from app.api.v1.endpoints import kgraph as kgraph_router

        app = FastAPI()
        app.include_router(kgraph_router.router)
        if superuser:
            app.dependency_overrides[get_current_active_user] = (
                lambda: SimpleNamespace(id=1, is_active=True, is_superuser=True))
            app.dependency_overrides[get_current_superuser] = (
                lambda: SimpleNamespace(id=1, is_active=True, is_superuser=True))
        else:
            # 非超管：让真实的 get_current_superuser 跑一遍 → 403
            app.dependency_overrides[get_current_active_user] = (
                lambda: SimpleNamespace(id=2, is_active=True, is_superuser=False))
        monkeypatch.setattr(
            kgraph_router, "graph_status",
            lambda: {"driver": "neo4j", "ok": graph_ok, "nodes": 251, "rels": 333})
        return TestClient(app), kgraph_router

    def test_health_requires_superuser(self, monkeypatch):
        """概念向量是全平台共享资产，卡片只在平台运营里 —— 接口口径必须一致。"""
        called = {"n": 0}

        client, router = self._client(monkeypatch, superuser=False)
        monkeypatch.setattr(
            router.kg_ontology, "concept_vector_health",
            lambda refresh=False: called.__setitem__("n", called["n"] + 1) or {"status": "ok"})

        resp = client.get("/kgraph/health")
        assert resp.status_code == 403
        assert called["n"] == 0, "权限拦截要在体检之前生效"

    def test_health_includes_vector_check(self, monkeypatch):
        client, router = self._client(monkeypatch)
        monkeypatch.setattr(
            router.kg_ontology, "concept_vector_health",
            lambda refresh=False: {"status": "ok", "checked": 5, "min_cosine": 1.0})

        body = client.get("/kgraph/health").json()
        assert body["ok"] is True
        assert body["vector_check"]["status"] == "ok"
        assert body["vector_check"]["min_cosine"] == 1.0

    def test_health_surfaces_stale_vectors(self, monkeypatch):
        """换过向量模型（存量与现算不同源）时，健康检查要如实报 stale。"""
        client, router = self._client(monkeypatch)
        monkeypatch.setattr(
            router.kg_ontology, "concept_vector_health",
            lambda refresh=False: {"status": "stale", "min_cosine": 0.31})

        body = client.get("/kgraph/health").json()
        assert body["vector_check"]["status"] == "stale"

    def test_health_skips_check_when_graph_down(self, monkeypatch):
        """图库不通时不白跑一轮体检：直接 unavailable，且健康检查本身照常返回。"""
        client, router = self._client(monkeypatch, graph_ok=False)
        called = {"n": 0}

        def fail_if_called(refresh=False):
            called["n"] += 1
            return {"status": "ok"}

        monkeypatch.setattr(router.kg_ontology, "concept_vector_health", fail_if_called)

        body = client.get("/kgraph/health").json()
        assert body["ok"] is False
        assert body["vector_check"]["status"] == "unavailable"
        assert called["n"] == 0

    def test_refresh_param_reaches_the_check(self, monkeypatch):
        """`refresh=true` 要能穿透到体检（缓存挡住时手动重跑用）。"""
        client, router = self._client(monkeypatch)
        seen: list[bool] = []

        def record(refresh=False):
            seen.append(refresh)
            return {"status": "ok"}

        monkeypatch.setattr(router.kg_ontology, "concept_vector_health", record)
        client.get("/kgraph/health")
        client.get("/kgraph/health?refresh=true")
        assert seen == [False, True]
