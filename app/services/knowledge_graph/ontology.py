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
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from app.core.config import settings
from app.services.knowledge_graph import seed_data
from app.services.knowledge_graph.store import Neo4jGraph, get_graph

log = logging.getLogger(__name__)


# ── 向量工具（embedding 计算 + 余弦）─────────────────────────────────────


def _embed_texts(texts: list[str]) -> Optional[list[list[float]]]:
    """批量向量：**固定用本地部署的 bge-m3**。

    概念向量与对齐查询向量必须同源；而概念向量是全局共享、写进图谱后长期不再重算的
    —— 若跟着某个知识库选的模型走，那个库换一次模型，整套概念向量就与查询向量不在
    同一个空间，对齐会**静默**失效。本地这台常驻服务不会变，所以固定用它
    （见 embedding_client.local_model_config）。

    向量服务不可用时返回 None（调用方降级为规范化精确匹配）。
    """
    try:
        from app.services import embedding_router
        from app.services.embedding_client import local_model_config

        return embedding_router.embed_texts(texts, local_model_config())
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
    概念 embedding 默认只在缺失时补，`force=True` 时用**当前**向量模型整体重算 ——
    换了本地向量模型以后，旧概念向量与新的查询向量不在同一个空间，必须能刷一遍。
    ⚠️ 拿不到向量（服务不可用时 `_embed_texts` 返回 None）时两种模式都**保留旧值**，
    绝不把已有向量写成 null。
    """
    graph = get_graph()
    counts = {"standards": 0, "job_roles": 0, "skills": 0, "concepts": 0, "rels": 0}

    # 概念 embedding：一次性批量计算（服务不可用时留空，对齐自动降级）
    concept_names = [c["name"] for c in seed_data.SKILL_CONCEPTS]
    embeddings = _embed_texts(concept_names)

    counts = _seed_neo4j(graph, tenant_id, embeddings, force)
    log.info("静态本体导入完成：tenant=%s %s", tenant_id, counts)
    return counts


def _seed_neo4j(graph: Neo4jGraph, tenant_id: int,
                embeddings: Optional[list[list[float]]], force: bool) -> dict[str, int]:
    counts = {"standards": 0, "job_roles": 0, "skills": 0, "concepts": 0, "rels": 0}

    # ⚠️ 静态本体层是**全平台共享**的（见 schema.STATIC_LABELS）：下面所有 MERGE / MATCH
    # **一律不带 tenant_id**。带上就成了「每个租户一份本体」，而唯一约束建在 `id` 上
    # （不含租户）—— 第二个租户灌的时候必然 ConstraintValidationFailed。
    # 节点/关系上的 tenant_id 仍然写，但用 `coalesce` 记「谁先灌的」：它只是溯源，
    # 不参与任何过滤（读取侧对静态层已豁免租户过滤，见 store.all_nodes）。
    for std in seed_data.STANDARDS:
        graph.run(
            "MERGE (n:IndustryStandard {id: $id}) "
            "SET n.name=$name, n.version=$version, n.issuer=$issuer, "
            "n.tenant_id=coalesce(n.tenant_id, $t)",
            t=tenant_id, **std)
        counts["standards"] += 1
    for role in seed_data.JOB_ROLES:
        graph.run(
            "MERGE (n:JobRole {id: $id}) "
            "SET n.name=$name, n.level=$level, n.description=$description, "
            "n.tenant_id=coalesce(n.tenant_id, $t)",
            t=tenant_id, **role)
        counts["job_roles"] += 1
    for skill in seed_data.REQUIRED_SKILLS:
        std_id = skill.get("standard") if isinstance(skill, dict) else None
        graph.run(
            "MERGE (n:RequiredSkill {id: $id}) "
            "SET n.name=$name, n.competency_level=$competency_level, "
            "n.tenant_id=coalesce(n.tenant_id, $t)",
            t=tenant_id, **{k: v for k, v in skill.items() if k != "standard"})
        counts["skills"] += 1
        if std_id:
            graph.run(
                "MATCH (s:IndustryStandard {id: $std}) "
                "MATCH (r:RequiredSkill {id: $skill}) "
                "MERGE (s)-[rel:MANDATES]->(r) "
                "SET rel.tenant_id = coalesce(rel.tenant_id, $t)",
                std=std_id, skill=skill["id"], t=tenant_id)
            counts["rels"] += 1
    for skill_id, role_id in seed_data.SKILL_QUALIFIES_ROLE:
        graph.run(
            "MATCH (r:RequiredSkill {id: $s}) "
            "MATCH (j:JobRole {id: $j}) "
            "MERGE (r)-[rel:QUALIFIES]->(j) "
            "SET rel.tenant_id = coalesce(rel.tenant_id, $t)",
            s=skill_id, j=role_id, t=tenant_id)
        counts["rels"] += 1
    # 概念向量：默认只在缺失时补（coalesce），force 且有新向量时整体覆盖。
    # ⚠️ 拿不到向量（服务不可用）时两种模式都不覆盖，否则会把已有向量写成 null
    overwrite_embedding = force and embeddings is not None
    for index, concept in enumerate(seed_data.SKILL_CONCEPTS):
        embedding = embeddings[index] if embeddings else None
        graph.run(
            "MERGE (n:IndustrySkillConcept {id: $id}) "
            "SET n.name=$name, n.category=$category, "
            "n.tenant_id=coalesce(n.tenant_id, $t), "
            "n.embedding="
            + ("$embedding" if overwrite_embedding
               else "coalesce(n.embedding, $embedding)"),
            t=tenant_id, embedding=embedding, **concept)
        counts["concepts"] += 1
    for concept_id, std_id in seed_data.CONCEPT_ALIGNS_STANDARD:
        graph.run(
            "MATCH (c:IndustrySkillConcept {id: $c}) "
            "MATCH (s:IndustryStandard {id: $s}) "
            "MERGE (c)-[rel:ALIGNS_WITH]->(s) "
            "SET rel.tenant_id = coalesce(rel.tenant_id, $t)",
            c=concept_id, s=std_id, t=tenant_id)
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


def load_concept_embeddings(tenant_id: Optional[int] = None) -> list[dict[str, Any]]:
    """取全平台共享的全部 IndustrySkillConcept（带 embedding）。

    方案 B 口径：静态本体层为公开权威标准，全平台全局共享一份。
    读取路径全面豁免租户过滤，任何租户调用均返回全量标准技能概念。
    保留 tenant_id 参数以保持调用方签名兼容。
    """
    return get_graph().run(
        "MATCH (c:IndustrySkillConcept) "
        "RETURN c.id AS id, c.name AS name, c.category AS category, "
        "c.embedding AS embedding")


def resolve_texts(texts: list[str], *, tenant_id: Optional[int] = None,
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


# ── 概念向量自检（只读体检，供 /kgraph/health 暴露）───────────────────────
#
# 要防的故障：换了本地向量模型 / 改了 LOCAL_EMBEDDING_API_BASE 之后**静默失效**。
# 概念向量是写进图谱后长期不重算的存量数据（seed 默认 coalesce，只在缺失时补），
# 换了服务以后存量向量还是旧模型算的、查询向量已是新模型算的；而两者维度都是
# 1024 —— 维度校验通过、cosine() 照算、接口全 200，只是相似度变成噪声：
# 对齐命中率暴跌、RESOLVED_TO 大面积缺失、差距分析跟着失真，**全程没有任何异常**。
# 所以必须有一个主动体检把「存量向量与现算向量是否同一空间」变成可观测的一行结论。

#: 同一模型重算同名文本，余弦应当 ≈ 1.0（本地 bge-m3 实测 1.000000，确定性输出）；
#: 换成另一个模型（哪怕维度相同）会掉到 0.3~0.6。留足余量，>= 0.95 才算同一空间。
_VECTOR_SAME_SPACE_MIN = 0.95
#: 抽样条数：够看出问题即可，不必把 129 个概念全算一遍
_VECTOR_SAMPLE_SIZE = 5
#: 结果缓存时长（秒）：健康检查会被轮询，不该每次都去打一次向量服务。
#: 异常态用更短的 TTL —— 向量服务恢复后不该被一个长缓存挡住 5 分钟。
_VECTOR_CHECK_TTL = 300.0
_VECTOR_CHECK_TTL_BAD = 60.0

_vector_check_cache: Optional[tuple[float, dict[str, Any]]] = None
_vector_check_lock = threading.Lock()


def _sample_evenly(items: list[Any], size: int) -> list[Any]:
    """等距抽样：**首尾都在内**的均匀取点，避免只看到 id 排在最前的那几个。

    概念是按 id 排序返回的，若只取前 N 个，某段区间的向量坏了就看不出来。
    """
    if size <= 0 or len(items) <= size:
        return list(items)
    if size == 1:
        return [items[0]]
    step = (len(items) - 1) / (size - 1)
    return [items[round(index * step)] for index in range(size)]


def concept_vector_health(*, sample_size: int = _VECTOR_SAMPLE_SIZE,
                          refresh: bool = False) -> dict[str, Any]:
    """只读体检：**存量**概念向量 与 用**当前**向量服务现算的向量 是否同一空间。

    抽 `sample_size` 个概念，取图里存的 embedding，再用当前 `LOCAL_EMBEDDING_API_BASE`
    现算同名文本的 embedding，逐个算余弦。

    status 取值（**永不抛异常**，健康检查本身不能失败）：

    - `ok`：抽样余弦 >= `_VECTOR_SAME_SPACE_MIN`，存量向量与当前服务同源，正常；
    - `stale`：明显低于 1.0 —— 存量向量是**别的模型**算的，需要
      `seed_ontology(force=True)` 重算（见 docs/knowledge-graph-construction.md 运维步骤）；
    - `empty`：图里一个带向量的概念都没有 —— 对齐必然退化成精确名称匹配；
    - `unavailable`：读图库失败，或向量服务不可用（此时对齐也在降级），无法判定。

    `refresh=True` 跳过缓存强制重跑；否则复用 `_VECTOR_CHECK_TTL` 秒内的结果。
    """
    global _vector_check_cache

    now = time.monotonic()
    if not refresh:
        with _vector_check_lock:
            cached = _vector_check_cache
        if cached is not None and now - cached[0] < cached[1].get("_ttl", _VECTOR_CHECK_TTL):
            return {k: v for k, v in cached[1].items() if k != "_ttl"}

    report = _run_vector_check(sample_size)
    ttl = _VECTOR_CHECK_TTL if report["status"] in ("ok", "stale", "empty") \
        else _VECTOR_CHECK_TTL_BAD
    with _vector_check_lock:
        _vector_check_cache = (now, {**report, "_ttl": ttl})
    return report


def _run_vector_check(sample_size: int) -> dict[str, Any]:
    """真正跑一次体检（不做缓存判断）。任何异常都转成 unavailable。"""
    try:
        # 复用 load_concept_embeddings：体检读到的就是对齐读到的同一份数据
        concepts = [c for c in load_concept_embeddings()
                    if c.get("embedding") and c.get("name")]
    except Exception as exc:  # noqa: BLE001 - 体检失败不能影响健康检查
        log.warning("概念向量自检：读图库失败 %s", exc)
        return {"status": "unavailable",
                "detail": f"读概念向量失败：{type(exc).__name__}: {exc}"}

    if not concepts:
        return {"status": "empty", "checked": 0,
                "detail": "图里没有带向量的概念 —— 向量对齐必然退化为精确名称匹配，"
                          "请先导入静态本体（POST /kgraph/ontology/seed）"}

    sample = _sample_evenly(concepts, sample_size)
    names = [c["name"] for c in sample]
    fresh = _embed_texts(names)
    if fresh is None or len(fresh) != len(sample):
        return {"status": "unavailable", "checked": 0,
                "detail": "向量服务不可用，无法现算向量做比对（此时对齐也在降级为"
                          "精确名称匹配，日志有「对齐 embedding 不可用」）"}

    scored = sorted(
        ((cosine(c["embedding"], vector), c["name"]) for c, vector in zip(sample, fresh)),
        key=lambda item: item[0],
    )
    scores = [score for score, _ in scored]
    worst_score, worst_name = scored[0]
    average = sum(scores) / len(scores)
    same_space = worst_score >= _VECTOR_SAME_SPACE_MIN
    return {
        "status": "ok" if same_space else "stale",
        "checked": len(scores),
        "min_cosine": round(worst_score, 6),
        "avg_cosine": round(average, 6),
        "model": _local_model_name(),
        "worst_concept": worst_name,
        "detail": (
            "存量概念向量与当前向量服务同源，正常"
            if same_space else
            f"存量概念向量不是当前模型算的（最低余弦 {worst_score:.4f}，"
            f"概念「{worst_name}」）—— 向量对齐正在产生噪声，"
            "请执行 POST /kgraph/ontology/seed 并带 {\"force\": true} 重算概念向量"
        ),
    }


def _local_model_name() -> str:
    """当前对齐用的向量模型名（取不到就空串，体检不因它失败）。"""
    try:
        from app.services.embedding_client import local_model_config

        return local_model_config().model
    except Exception:  # noqa: BLE001
        return ""
