"""静态本体导入（Ontology Seeding）与向量对齐桥梁（Entity Resolution）。

- seed_ontology：把 seed_data 的真实标准导入静态层（幂等 MERGE——种子导入是
  管理动作、单线程执行，允许对静态层 MERGE；**业务 ETL 期间对静态层只 MATCH**，
  见 ingestion.py 的写锁规范）；IndustrySkillConcept 计算并写入 embedding 属性；
- resolve_candidates / align_knowledge_points：模块 3 —— 课程技能文本与
  IndustrySkillConcept 的余弦相似度对齐，>= KGRAPH_ALIGN_THRESHOLD(0.85) 建
  RESOLVED_TO，低于阈值产出待审候选（不 MERGE 进静态层，防图谱碎片化）。
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from app.core.config import settings
from app.services.knowledge_graph import seed_data
from app.services.knowledge_graph.store import MockGraph, Neo4jGraph, get_graph

log = logging.getLogger(__name__)


# ── 向量工具（embedding 计算 + 余弦）─────────────────────────────────────


def _embed_texts(texts: list[str]) -> Optional[list[list[float]]]:
    """批量向量。向量服务不可用/未配置时返回 None（调用方降级精确匹配）。"""
    try:
        from app.services import embedding_router

        return embedding_router.embed_texts(texts, None)
    except Exception as exc:  # noqa: BLE001 - 对齐是增强能力，缺向量服务必须降级
        log.warning("对齐 embedding 不可用，降级精确名称匹配：%s", exc)
        return None


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


# ── 模块 2：静态本体导入 ─────────────────────────────────────────────────


def seed_ontology(*, tenant_id: int, force: bool = False) -> dict[str, int]:
    """导入真实标准种子（幂等）。返回计数摘要。

    种子导入是管理员触发的单线程动作，静态层允许 MERGE（IF NOT EXISTS 语义）；
    embedding 只在缺失或 force 时重算（向量服务可用时）。
    """
    graph = get_graph()
    counts = {"standards": 0, "job_roles": 0, "skills": 0, "concepts": 0, "rels": 0}

    # 概念 embedding：一次性批量计算（服务不可用时留空，对齐自动降级）
    concept_names = [c["name"] for c in seed_data.SKILL_CONCEPTS]
    embeddings = _embed_texts(concept_names)

    if isinstance(graph, Neo4jGraph):
        counts = _seed_neo4j(graph, tenant_id, embeddings, force)
    else:
        counts = _seed_mock(graph, tenant_id, embeddings)
    log.info("静态本体导入完成：tenant=%s %s", tenant_id, counts)
    return counts


def _seed_neo4j(graph: Neo4jGraph, tenant_id: int,
                embeddings: Optional[list[list[float]]], force: bool) -> dict[str, int]:
    counts = {"standards": 0, "job_roles": 0, "skills": 0, "concepts": 0, "rels": 0}
    for std in seed_data.STANDARDS:
        graph.run(
            "MERGE (n:IndustryStandard {id: $id, tenant_id: $t}) "
            "SET n.name=$name, n.version=$version, n.issuer=$issuer",
            t=tenant_id, **std)
        counts["standards"] += 1
    for role in seed_data.JOB_ROLES:
        graph.run(
            "MERGE (n:JobRole {id: $id, tenant_id: $t}) "
            "SET n.name=$name, n.level=$level, n.description=$description",
            t=tenant_id, **role)
        counts["job_roles"] += 1
    for skill in seed_data.REQUIRED_SKILLS:
        std_id = skill.get("standard") if isinstance(skill, dict) else None
        graph.run(
            "MERGE (n:RequiredSkill {id: $id, tenant_id: $t}) "
            "SET n.name=$name, n.competency_level=$competency_level",
            t=tenant_id, **{k: v for k, v in skill.items() if k != "standard"})
        counts["skills"] += 1
        if std_id:
            # 关系上必须写 tenant_id：读取侧 all_rels 按 r.tenant_id 过滤，
            # 只写在节点上的话这些边「写得进、读不出」（见 ingestion._ingest_neo4j）
            graph.run(
                "MATCH (s:IndustryStandard {id: $std, tenant_id: $t}) "
                "MATCH (r:RequiredSkill {id: $skill, tenant_id: $t}) "
                "MERGE (s)-[rel:MANDATES]->(r) SET rel.tenant_id = $t",
                std=std_id, skill=skill["id"], t=tenant_id)
            counts["rels"] += 1
    for skill_id, role_id in seed_data.SKILL_QUALIFIES_ROLE:
        graph.run(
            "MATCH (r:RequiredSkill {id: $s, tenant_id: $t}) "
            "MATCH (j:JobRole {id: $j, tenant_id: $t}) "
            "MERGE (r)-[rel:QUALIFIES]->(j) SET rel.tenant_id = $t",
            s=skill_id, j=role_id, t=tenant_id)
        counts["rels"] += 1
    for index, concept in enumerate(seed_data.SKILL_CONCEPTS):
        embedding = embeddings[index] if embeddings else None
        graph.run(
            "MERGE (n:IndustrySkillConcept {id: $id, tenant_id: $t}) "
            "SET n.name=$name, n.category=$category, "
            "n.embedding=coalesce(n.embedding, $embedding)",
            t=tenant_id, embedding=embedding, **concept)
        counts["concepts"] += 1
    for concept_id, std_id in seed_data.CONCEPT_ALIGNS_STANDARD:
        graph.run(
            "MATCH (c:IndustrySkillConcept {id: $c, tenant_id: $t}) "
            "MATCH (s:IndustryStandard {id: $s, tenant_id: $t}) "
            "MERGE (c)-[rel:ALIGNS_WITH]->(s) SET rel.tenant_id = $t",
            c=concept_id, s=std_id, t=tenant_id)
        counts["rels"] += 1
    return counts


def _seed_mock(graph: MockGraph, tenant_id: int,
               embeddings: Optional[list[list[float]]]) -> dict[str, int]:
    counts = {"standards": 0, "job_roles": 0, "skills": 0, "concepts": 0, "rels": 0}
    for std in seed_data.STANDARDS:
        graph.upsert_node(label="IndustryStandard", node_id=std["id"],
                          tenant_id=tenant_id,
                          props={**std, "tenant_id": tenant_id})
        counts["standards"] += 1
    for role in seed_data.JOB_ROLES:
        graph.upsert_node(label="JobRole", node_id=role["id"], tenant_id=tenant_id,
                          props={**role, "tenant_id": tenant_id})
        counts["job_roles"] += 1
    for skill in seed_data.REQUIRED_SKILLS:
        props = {k: v for k, v in skill.items() if k != "standard"}
        std_for_rel = skill.get("standard")
        graph.upsert_node(label="RequiredSkill", node_id=skill["id"],
                          tenant_id=tenant_id, props={**props, "tenant_id": tenant_id})
        graph.upsert_rel(src=("IndustryStandard", std_for_rel),
                         dst=("RequiredSkill", skill["id"]), rel="MANDATES",
                         tenant_id=tenant_id)
        counts["skills"] += 1
        counts["rels"] += 1
    for skill_id, role_id in seed_data.SKILL_QUALIFIES_ROLE:
        graph.upsert_rel(src=("RequiredSkill", skill_id), dst=("JobRole", role_id),
                         rel="QUALIFIES", tenant_id=tenant_id)
        counts["rels"] += 1
    for index, concept in enumerate(seed_data.SKILL_CONCEPTS):
        embedding = embeddings[index] if embeddings else None
        graph.upsert_node(label="IndustrySkillConcept", node_id=concept["id"],
                          tenant_id=tenant_id,
                          props={**concept, "embedding": embedding,
                                 "tenant_id": tenant_id})
        counts["concepts"] += 1
    for concept_id, std_id in seed_data.CONCEPT_ALIGNS_STANDARD:
        graph.upsert_rel(src=("IndustrySkillConcept", concept_id),
                         dst=("IndustryStandard", std_id), rel="ALIGNS_WITH",
                         tenant_id=tenant_id)
        counts["rels"] += 1
    return counts


# ── 模块 3：向量对齐桥梁 ─────────────────────────────────────────────────


@dataclass
class AlignmentResult:
    """一个知识点文本的对齐结果。

    kp_node_id 由 ETL 回填（该知识点在图里的节点 id），建 RESOLVED_TO 用。
    """

    text: str
    matched: bool = False
    concept_id: Optional[str] = None
    concept_name: Optional[str] = None
    similarity: float = 0.0
    kp_node_id: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)


def load_concept_embeddings(tenant_id: int) -> list[dict[str, Any]]:
    """取本租户的全部 IndustrySkillConcept（带 embedding）。"""
    graph = get_graph()
    if isinstance(graph, Neo4jGraph):
        rows = graph.run(
            "MATCH (c:IndustrySkillConcept {tenant_id: $t}) "
            "RETURN c.id AS id, c.name AS name, c.category AS category, "
            "c.embedding AS embedding", t=tenant_id)
        return rows
    nodes = graph.all_nodes(tenant_id=tenant_id, label="IndustrySkillConcept", limit=1000)
    return [{"id": n["id"], "name": n.get("name"), "category": n.get("category"),
             "embedding": n.get("embedding")} for n in nodes]


def resolve_texts(texts: list[str], *, tenant_id: int,
                  threshold: Optional[float] = None) -> list[AlignmentResult]:
    """批量把课程技能文本对齐到标准概念。

    相似度 >= threshold（默认 KGRAPH_ALIGN_THRESHOLD=0.85）命中；
    无向量服务时降级为规范化精确匹配（命中=1.0，否则不命中——不猜）。
    """
    threshold = threshold if threshold is not None else settings.KGRAPH_ALIGN_THRESHOLD
    concepts = [c for c in load_concept_embeddings(tenant_id) if c.get("name")]
    if not concepts:
        return [AlignmentResult(text=t) for t in texts]

    embeddings = _embed_texts(texts)
    results: list[AlignmentResult] = []
    for index, text in enumerate(texts):
        result = AlignmentResult(text=text)
        if embeddings is not None:
            query = embeddings[index]
            scored = sorted(
                (
                    {"concept_id": c["id"], "concept_name": c["name"],
                     "similarity": round(cosine(query, c.get("embedding") or []), 4)}
                    for c in concepts
                ),
                key=lambda item: -item["similarity"],
            )
            result.candidates = scored[:3]
            if scored and scored[0]["similarity"] >= threshold:
                best = scored[0]
                result.matched = True
                result.concept_id = best["concept_id"]
                result.concept_name = best["concept_name"]
                result.similarity = best["similarity"]
        else:
            # 降级：规范化精确匹配（去空白/大小写），宁缺毋滥
            normalized = text.replace(" ", "").lower()
            for concept in concepts:
                if concept["name"].replace(" ", "").lower() == normalized:
                    result.matched = True
                    result.concept_id = concept["id"]
                    result.concept_name = concept["name"]
                    result.similarity = 1.0
                    break
        results.append(result)
    return results


def pending_candidates(results: list[AlignmentResult]) -> list[dict[str, Any]]:
    """未命中（低于阈值）的待审候选：绝不直接 MERGE 进静态层，防碎片化。"""
    return [
        {"text": r.text, "top_candidates": r.candidates}
        for r in results
        if not r.matched
    ]
