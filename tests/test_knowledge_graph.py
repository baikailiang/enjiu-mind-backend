"""产教融合知识图谱（新架构）测试：Schema/约束、本体种子、向量对齐、
ETL 写锁与幂等、防御性推理。Mock 驱动全覆盖；真实 Neo4j（可选，
TEST_NEO4J_URI）验证约束创建与 Cypher 写锁语句。
"""
import asyncio
import json

import pytest

from app.core.config import settings
from app.services.knowledge_graph import (
    ingestion,
    ontology,
    reasoning,
    schema as kg_schema,
    seed_data,
)
from app.services.knowledge_graph.store import MockGraph, get_graph, reset_graph


@pytest.fixture
def mock_graph(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "KGRAPH_STORE_TYPE", "mock")
    monkeypatch.setattr(settings, "KGRAPH_MOCK_DB_PATH", str(tmp_path / "kg.db"))
    reset_graph()
    yield get_graph()
    reset_graph()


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
            "MANDATES", "QUALIFIES", "PREREQUISITE_OF",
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

    def test_mock_constraint_init(self, mock_graph):
        created = mock_graph.init_constraints()
        assert created["unique_id"] >= len(kg_schema.NODE_LABELS)


# ═══════════════════════════ 模块 2：本体种子 ═══════════════════════════


class TestOntologySeeding:
    def test_seed_creates_static_network(self, mock_graph, monkeypatch):
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        counts = ontology.seed_ontology(tenant_id=1)
        assert counts["standards"] == len(seed_data.STANDARDS)
        assert counts["job_roles"] == len(seed_data.JOB_ROLES)
        assert counts["skills"] == len(seed_data.REQUIRED_SKILLS)
        assert counts["concepts"] == len(seed_data.SKILL_CONCEPTS)
        assert counts["rels"] > 0
        # 静态因果链可遍历：JavaWeb 标准 -> 必备技能 -> 岗位
        rows = mock_graph.neighbors(label="RequiredSkill",
                                    node_id="req-springboot",
                                    tenant_id=1, rel="QUALIFIES", limit=5)
        roles = rows[0]["_neighbors"]
        assert any(r["name"] == "Java 后端开发工程师" for r in roles)

    def test_seed_idempotent(self, mock_graph, monkeypatch):
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        first = ontology.seed_ontology(tenant_id=1)
        second = ontology.seed_ontology(tenant_id=1)
        health = mock_graph.health()
        assert first == second
        assert health["nodes"] == (
            len(seed_data.STANDARDS) + len(seed_data.JOB_ROLES)
            + len(seed_data.REQUIRED_SKILLS) + len(seed_data.SKILL_CONCEPTS)
        )


# ═══════════════════════════ 模块 3：向量对齐 ═══════════════════════════


class TestAlignment:
    def _seeded(self, mock_graph, monkeypatch):
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        ontology.seed_ontology(tenant_id=1)

    def test_exact_fallback_match(self, mock_graph, monkeypatch):
        """无向量服务：规范化精确匹配命中（相似度 1.0），不猜近似。"""
        self._seeded(mock_graph, monkeypatch)
        results = ontology.resolve_texts(["SpringBoot框架开发"], tenant_id=1)
        assert results[0].matched and results[0].similarity == 1.0
        assert results[0].concept_name == "SpringBoot框架开发"
        # 模糊但不等值的文本不命中（宁缺毋滥）
        weak = ontology.resolve_texts(["Spring全家桶快速上手"], tenant_id=1)
        assert not weak[0].matched
        assert ontology.pending_candidates(weak)

    def test_cosine_threshold(self, mock_graph):
        assert ontology.cosine([1, 0], [1, 0]) == pytest.approx(1.0)
        assert ontology.cosine([1, 0], [0, 1]) == pytest.approx(0.0)
        assert ontology.cosine([], []) == 0.0

    def test_embedding_similarity_gate(self, mock_graph, monkeypatch):
        """有向量服务时：>= 0.85 命中、< 0.85 不命中。"""
        self._seeded(mock_graph, monkeypatch)

        # 4 维域间正交的向量空间：default 概念占第 4 维，与所有查询正交
        def fake_embed(texts):
            out = []
            for text in texts:
                lowered = text.lower()
                if "springboot" in lowered or "spring boot" in lowered.replace(" ", ""):
                    out.append([1.0, 0.0, 0.0, 0.0])      # 概念与同名查询同向
                elif "企业级" in text:
                    out.append([0.95, 0.31, 0.0, 0.0])    # cos≈0.95 >= 0.85
                elif "机器人" in text and "入门" in text:
                    out.append([0.0, 0.0, 0.6, 0.8])      # 查询侧：cos=0.6 < 0.85
                elif "机器人" in text:
                    out.append([0.0, 0.0, 1.0, 0.0])      # 概念侧
                else:
                    out.append([0.0, 0.0, 0.0, 1.0])      # 其余概念：与查询全正交
            return out

        monkeypatch.setattr(ontology, "_embed_texts", fake_embed)
        # seed 阶段也用同一 fake（给概念写入 embedding）
        ontology.seed_ontology(tenant_id=1)
        results = ontology.resolve_texts(
            ["SpringBoot 框架开发", "spring boot 企业级开发实战",
             "工业机器人示教编程入门"], tenant_id=1)
        assert results[0].matched
        assert results[1].matched and results[1].similarity >= 0.85
        assert not results[2].matched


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
                        kp_node_id="kb1:kp:SpringBoot框架开发"),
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

    def test_etl_builds_dynamic_graph(self, mock_graph, monkeypatch):
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        ontology.seed_ontology(tenant_id=1)
        counts = ingestion.ingest_extraction(
            tenant_id=1, kb_id=1, task_id="t-1", kb_name="软件技术专业",
            extraction=_sample_extraction(), alignments=_aligned_points())
        assert counts["nodes"] == 1 + 1 + 2 + 1 + 1  # 专业+课程+知识点+实训+工具
        assert counts["edges"] >= 5
        assert counts["aligned"] == 1
        # 链路可遍历：课程 -> 实训 -> 工具
        course = mock_graph.neighbors(label="CourseInstance",
                                      node_id="kb1:course:Java程序设计",
                                      tenant_id=1, rel="PRACTICED_BY", limit=5)
        assert course and course[0]["_neighbors"][0]["name"] == "电商后端实训"
        # 桥梁：知识点 RESOLVED_TO 标准概念
        kp = mock_graph.neighbors(label="KnowledgePoint",
                                  node_id="kb1:kp:SpringBoot框架开发",
                                  tenant_id=1, rel="RESOLVED_TO", limit=5)
        assert kp and kp[0]["_neighbors"]

    def test_etl_idempotent_rerun(self, mock_graph, monkeypatch):
        """同任务重跑：计数不变（provenance 清理 + MERGE 幂等）。"""
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        ontology.seed_ontology(tenant_id=1)
        args = dict(tenant_id=1, kb_id=1, task_id="t-1", kb_name="软件技术专业",
                    extraction=_sample_extraction(), alignments=_aligned_points())
        first = ingestion.ingest_extraction(**args)
        second = ingestion.ingest_extraction(**args)
        assert first == second
        health = mock_graph.health()
        static_count = (len(seed_data.STANDARDS) + len(seed_data.JOB_ROLES)
                        + len(seed_data.REQUIRED_SKILLS)
                        + len(seed_data.SKILL_CONCEPTS))
        assert health["nodes"] == static_count + first["nodes"]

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


def _seeded_graph(mock_graph, monkeypatch):
    monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
    ontology.seed_ontology(tenant_id=1)
    ingestion.ingest_extraction(
        tenant_id=1, kb_id=1, task_id="t-1", kb_name="软件技术专业",
        extraction=_sample_extraction(), alignments=_aligned_points())
    # 学生基线：已掌握 Linux（概念对齐存在），课程未覆盖 -> 检验基线并入
    mock_graph.upsert_node(
        label="Student", node_id="stu-1", tenant_id=1,
        props={"name": "张三", "student_no": "2023001", "task_id": "demo"})
    mock_graph.upsert_node(
        label="CompetencyBaseline", node_id="base-1", tenant_id=1,
        props={"mastered_skills": ["Linux操作系统"], "tir_score": 0.62,
               "last_updated": "2026-09", "task_id": "demo"})
    mock_graph.upsert_rel(src=("Student", "stu-1"),
                          dst=("CompetencyBaseline", "base-1"),
                          rel="CURRENT_COMPETENCY", tenant_id=1,
                          props={"task_id": "demo"})


class TestReasoning:
    def test_defensive_chain_no_practicum_no_align(self, mock_graph, monkeypatch):
        """缺实训、缺对齐、无该学生的场景：证据链不断裂，缺失项为空不抛。"""
        _seeded_graph(mock_graph, monkeypatch)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=1, question="我还差什么技能？",
            course_names=["Java程序设计", "图论"],  # 第二门课图里没有
            target_job_role="Java 后端"))
        coverage = result["evidence"]["course_coverage"]
        assert coverage[0]["found"] and coverage[0]["practicums"]  # 有实训
        assert coverage[1]["found"] is False  # 不存在的课：不炸、标记未找到
        # 面向不存在的岗位：证据为空列表，仍正常返回
        result2 = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=1, question="x", course_names=[],
            target_job_role="厨师"))
        assert result2["evidence"]["role_evidence"] == []

    def test_gap_analysis_math(self, mock_graph, monkeypatch):
        """Gap = 岗位要求概念 - (课程覆盖 ∪ 基线已掌握)。"""
        _seeded_graph(mock_graph, monkeypatch)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=1, question="差距分析",
            course_names=["Java程序设计"], target_job_role="Java 后端",
            student_no="2023001"))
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
        # 基线信息进入了证据链
        baseline = result["evidence"]["role_evidence"][0]["baseline"]
        assert baseline and baseline["tir_score"] == 0.62

    def test_llm_degraded_without_model(self, mock_graph, monkeypatch):
        """无可用 LLM：degraded=true、answer=None、接口语义完整。"""
        _seeded_graph(mock_graph, monkeypatch)

        def no_model(db, *a, **kw):
            raise RuntimeError("模型中心里没有可用的大语言模型")

        from app.services import rag_chat_service

        monkeypatch.setattr(rag_chat_service, "resolve_chat_llm", no_model)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=1, question="x", course_names=["Java程序设计"],
            target_job_role="Java 后端"))
        assert result["degraded"] and result["answer"] is None
        assert result["evidence"]["gap_analysis"]["gap_concepts"]

    def test_llm_answer_generated(self, mock_graph, monkeypatch):
        """有 LLM：四段式回答生成（stub 模型）。"""
        _seeded_graph(mock_graph, monkeypatch)
        from app.core.workflow_engine.executors import llm as wf_llm
        from app.core.workflow_engine.executors.llm import LlmConfig

        monkeypatch.setattr(
            "app.services.rag_chat_service.resolve_chat_llm",
            lambda db, *a, **kw: LlmConfig("zhipu", "glm-4", "https://x", "k"))

        async def fake_chat(cfg, messages, **kw):
            return "【已有基线】…【技能差距】…【工具脱节】…【弥补方案】…", None, "stop"

        monkeypatch.setattr(wf_llm, "chat_completion", fake_chat)
        result = asyncio.run(reasoning.gap_analysis(
            None, tenant_id=1, question="我还差什么技能？",
            course_names=["Java程序设计"], target_job_role="Java 后端",
            student_no="2023001"))
        assert not result["degraded"]
        assert "技能差距" in result["answer"]
        assert result["model"] == "glm-4"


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
    # 静态本体 id 是全局的（唯一约束 `REQUIRE n.id IS UNIQUE` 建在 id 上、
    # 不含 tenant_id），第二个租户根本灌不进去（实测 ConstraintValidationFailed），
    # 所以本体相关用例只能落在已经灌过本体的那个租户上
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

        nodes = neo4j_graph.all_nodes(tenant_id=self.TENANT, limit=500)
        rels = neo4j_graph.all_rels(tenant_id=self.TENANT, limit=500)

        assert len(nodes) == counts["nodes"], (
            "节点写进去却读不出来：检查 _ingest_neo4j 是否给节点 SET 了 tenant_id")
        assert len(rels) == counts["edges"], (
            "关系写进去却读不出来：检查 _ingest_neo4j 是否给关系 SET 了 tenant_id")

        # 边两端都要落在读得到的节点集合里，否则前端画不出线
        ids = {f"{n['label']}:{n['id']}" for n in nodes}
        for rel in rels:
            assert rel["source"] in ids and rel["target"] in ids, (
                f"边 {rel['type']} 的端点不在节点集合里：{rel['source']} -> {rel['target']}")

        # 任务级图谱接口按 n.task_id 挑节点，缺这个属性就一个都选不出来
        tagged = [n for n in nodes if n.get("task_id") == "kg-readpath-test"]
        assert len(tagged) == counts["nodes"], (
            "节点缺 task_id：任务级图谱接口（GET .../import-tasks/{task}/graph）"
            "会返回空图")

    def test_ontology_relations_carry_tenant_id(self, neo4j_graph):
        """本体关系必须带 tenant_id，否则带租户过滤的读取一条都看不到。

        重跑一次 seed 是幂等的（MERGE + SET），既验证写入语句，也把存量关系补上。
        不做清理：本体是正常 setup 数据，本来就应该留在图里。
        """
        counts = ontology._seed_neo4j(
            neo4j_graph, self.ONTOLOGY_TENANT, embeddings=None, force=False)
        assert counts["rels"] > 0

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

    def test_resolved_to_bridge_is_readable(self, neo4j_graph):
        """对齐桥梁（RESOLVED_TO）指向静态概念，也必须能被读路径看到。"""
        ontology._seed_neo4j(
            neo4j_graph, self.ONTOLOGY_TENANT, embeddings=None, force=False)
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

    TASK_ID = "t-graph-api"

    def _build_client(self, tmp_path, monkeypatch):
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

        # 图存储换成 Mock：语义与 Neo4j 一致，但不依赖外部图库
        monkeypatch.setattr(settings, "KGRAPH_STORE_TYPE", "mock")
        monkeypatch.setattr(settings, "KGRAPH_MOCK_DB_PATH", str(tmp_path / "kg.db"))
        reset_graph()

        # 灌一份静态本体 + 一次带对齐的抽取（对齐命中第一个标准概念）
        monkeypatch.setattr(ontology, "_embed_texts", lambda texts: None)
        ontology.seed_ontology(tenant_id=1)
        concept = seed_data.SKILL_CONCEPTS[0]
        ingestion.ingest_extraction(
            tenant_id=1, kb_id=1, task_id=self.TASK_ID, kb_name="软件技术专业",
            extraction=_sample_extraction(),
            alignments=[AlignmentResult(
                text="SpringBoot框架开发", matched=True,
                concept_id=concept["id"], concept_name=concept["name"],
                similarity=0.95, kp_node_id="kb1:kp:SpringBoot框架开发")],
        )

        with SessionFactory() as db:
            db.add(User(id=1, username="alice", hashed_password="x", tenant_id=1))
            db.add(KnowledgeBase(id=1, name="软件技术", description="d", tenant_id=1,
                                 visibility="PUBLIC_TENANT", owner_id=1))
            db.add(KnowledgeImportTask(
                task_id=self.TASK_ID, batch_id="b1", kb_id=1,
                filename="课程大纲.md", config="{}", image_paths_json="[]",
                status="success", result_json=(
                    '{"kg": {"status": "built", "node_count": 5,'
                    ' "edge_count": 5, "model": "test-model"}}'),
                tenant_id=1, owner_id=1))
            db.commit()

        def override_db():
            db = SessionFactory()
            try:
                yield db
            finally:
                db.close()

        def override_user():
            return SimpleNamespace(id=1, is_active=True, is_superuser=False,
                                   tenant_id=1, username="alice")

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

    def test_no_edge_has_missing_endpoint(self, tmp_path, monkeypatch):
        client = self._build_client(tmp_path, monkeypatch)
        resp = client.get(f"/knowledge/1/import-tasks/{self.TASK_ID}/graph")
        assert resp.status_code == 200, resp.text
        body = resp.json()

        uids = {n["uid"] for n in body["nodes"]}
        assert body["edges"], "用例本身没造出关系，测试无意义"
        dangling = [e for e in body["edges"]
                    if e["source"] not in uids or e["target"] not in uids]
        assert not dangling, (
            f"有 {len(dangling)} 条边的端点不在 nodes 里，前端会静默丢弃："
            f"{[(e['type'], e['target']) for e in dangling][:3]}")

    def test_aligned_concept_is_included(self, tmp_path, monkeypatch):
        """对齐到的静态概念要一起返回，否则 RESOLVED_TO 在画布上画不出来。"""
        client = self._build_client(tmp_path, monkeypatch)
        body = client.get(
            f"/knowledge/1/import-tasks/{self.TASK_ID}/graph").json()

        labels = {n["label"] for n in body["nodes"]}
        assert "IndustrySkillConcept" in labels, (
            "接口没有把对齐到的本体概念带进 nodes")
        resolved = [e for e in body["edges"] if e["type"] == "RESOLVED_TO"]
        assert resolved, "用例本身没有对齐关系"
