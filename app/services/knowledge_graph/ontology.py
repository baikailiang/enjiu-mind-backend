"""静态本体导入（Ontology Seeding）与向量对齐桥梁（Entity Resolution）。

- seed_ontology：编排「seed_data → DB 词表（平台级）→ 发布投影到图库静态层」，
  权威源与发布记录见 ontology_store；**业务 ETL 期间对静态层只 MATCH**，
  见 ingestion.py 的写锁规范；
- resolve_candidates / align_knowledge_points：模块 3 —— 课程技能文本与
  IndustrySkillConcept 的余弦相似度对齐，>= settings.KGRAPH_ALIGN_THRESHOLD
  建 RESOLVED_TO，低于阈值产出待审候选（不 MERGE 进静态层，防图谱碎片化）。
"""
from __future__ import annotations

import logging
import math
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional, Sequence

from app.core.config import settings
from app.services.knowledge_graph.store import get_graph

if TYPE_CHECKING:  # 避免 models/service 循环导入，仅类型检查用
    from sqlalchemy.orm import Session

try:  # numpy 在仓库里已经是硬依赖；极端精简环境缺了它也要能降级跑
    import numpy as np
except Exception:  # noqa: BLE001
    np = None  # type: ignore[assignment]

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


# ── 概念向量索引（对齐的检索侧）─────────────────────────────────────────


class _ConceptVectorIndex:
    """把全部概念向量归一化成矩阵，一次矩阵乘出 top-k。

    以前每条知识点文本都要对 129 / 5000 个概念逐个 `cosine()`，向量越多越慢；
    这里把「概念侧」的归一化成本摊到一次构建上，查询侧只做一次矩阵乘。没有
    numpy 时退回逐条余弦，语义完全一致。

    索引只缓存**概念向量**；查询文本的向量仍由当前向量服务现算，所以换模型后
    只要发布重算概念向量 / 等 TTL 失效即可，不会把两种向量空间混在一起。
    """

    def __init__(self, concepts: Sequence[dict[str, Any]]):
        self.items = [dict(c) for c in concepts if c.get("name")]
        self._vector_items: list[dict[str, Any]] = []
        self._matrix: Optional[Any] = None
        if np is None:
            return
        # 维度取**出现最多的那个**，而不是第一条：首条若是历史脏数据（换模型残留），
        # 按首条定维度会把整批正常向量都跳过。
        dims = [len(c["embedding"]) for c in self.items if c.get("embedding")]
        if not dims:
            return
        dim = Counter(dims).most_common(1)[0][0]
        rows: list[Any] = []
        for item in self.items:
            embedding = item.get("embedding")
            if not embedding or len(embedding) != dim:
                # 维度不一致（历史脏数据 / 换模型后没重算）：这一条不进入索引，
                # 但仍留在 items 里供精确名称匹配，不能让它把整批搜索拖崩
                continue
            vector = np.asarray(embedding, dtype=np.float32)
            norm = float(np.linalg.norm(vector))
            if norm == 0:
                continue
            rows.append(vector / norm)
            self._vector_items.append(item)
        if rows:
            self._matrix = np.vstack(rows)

    @property
    def has_embeddings(self) -> bool:
        return self._matrix is not None and bool(self._vector_items)

    def search(self, query: Sequence[float], top_k: int = 3) -> list[dict[str, Any]]:
        """返回 top_k 个候选；query 为空 / 维度不符时按逐条余弦兜底。"""
        if not query:
            return []
        if self._matrix is not None and len(query) == self._matrix.shape[1]:
            vector = np.asarray(query, dtype=np.float32)
            norm = float(np.linalg.norm(vector))
            if norm == 0:
                return []
            scores = self._matrix @ (vector / norm)
            order = np.argsort(-scores)[:max(1, int(top_k))]
            return [
                {
                    "concept_id": self._vector_items[int(index)]["id"],
                    "concept_name": self._vector_items[int(index)]["name"],
                    "similarity": round(float(scores[int(index)]), 4),
                }
                for index in order
            ]
        scored = sorted(
            (
                {
                    "concept_id": item["id"],
                    "concept_name": item["name"],
                    "similarity": round(
                        cosine(query, item.get("embedding") or []), 4),
                }
                for item in self.items
            ),
            key=lambda entry: -entry["similarity"],
        )
        return scored[:max(1, int(top_k))]


#: 缓存键带上 loader 的函数身份：测试里 monkeypatch 掉 load_concept_embeddings 后
#: 会自然换一把钥匙，不会读到上一个用例的概念矩阵。缓存条目**持有 loader 引用**，
#: 否则函数被回收后新替身可能复用同一个 id()，造成跨用例的假命中。
_index_cache: dict[
    tuple[Optional[int], int], tuple[float, Any, _ConceptVectorIndex]
] = {}
_index_lock = threading.Lock()


def invalidate_concept_index() -> None:
    """发布 / 晋升 / 重新导入本体后调用：本进程立即看到新词表。"""
    with _index_lock:
        _index_cache.clear()


def _get_concept_index(tenant_id: Optional[int]) -> _ConceptVectorIndex:
    loader = load_concept_embeddings
    key = (tenant_id, id(loader))
    now = time.monotonic()
    ttl = max(0.0, float(settings.KGRAPH_VECTOR_INDEX_TTL))
    if ttl > 0:
        with _index_lock:
            cached = _index_cache.get(key)
        if (cached is not None and cached[1] is loader
                and now - cached[0] < ttl):
            return cached[2]
    index = _ConceptVectorIndex(loader(tenant_id))
    if ttl > 0:
        with _index_lock:
            _index_cache[key] = (now, loader, index)
    return index


# ── 模块 2：静态本体导入 ─────────────────────────────────────────────────


def seed_ontology(db: "Session", *, force: bool = False,
                  strict_vectors: bool = False) -> dict[str, Any]:
    """把种子标准导入 DB（平台级），再发布到图库静态层。

    权威源是 MySQL 词表（见 `ontology_store`），这里只做两步编排：
    `import_seed` 幂等写入平台词表（tenant_id=0），`publish` 投影到 Neo4j
    并留下发布记录。

    `strict_vectors=False`（默认）允许「结构先上、向量后补」，供首次播种 /
    离线部署；`force=True` 用当前向量模型整体重算概念向量。
    """
    from app.services.knowledge_graph import ontology_store
    from app.models.kg_ontology import PLATFORM_TENANT_ID

    counts = ontology_store.import_seed(db, tenant_id=PLATFORM_TENANT_ID)
    release = ontology_store.publish(
        db, tenant_id=PLATFORM_TENANT_ID, force=force,
        strict_vectors=strict_vectors)
    result = {
        **counts,
        "release_id": int(release["release_id"]),
        "vector_status": release.get("vector_status", "ok"),
        "warning": release.get("warning", ""),
    }
    log.info("静态本体导入完成：%s", counts)
    return result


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
    # 本次对齐是不是在降级模式下完成的（向量服务不可用 / 概念库为空）。
    # 与「未达阈值」区分：后者是正常结果，前者是系统能力缺失，必须让任务结果看见。
    degraded: bool = False
    degrade_reason: str = ""


def load_concept_embeddings(tenant_id: Optional[int] = None) -> list[dict[str, Any]]:
    """取当前租户可见的全部 IndustrySkillConcept（带 embedding）。

    可见范围 = **平台级（tenant_id=0）∪ 本租户**：平台词表人人可见，租户自定义
    的概念只对创建它的租户出现。以前这里完全不按租户过滤（方案 B：静态层全局
    共享一份），一旦允许租户自定义词条，A 校的私有概念就会被 B 校的对齐命中，
    所以隔离条件必须下沉到这条读取路径。

    `tenant_id=None` 是平台体检（`/kgraph/health`）用的「全量」口径。
    """
    if tenant_id is None:
        cypher = (
            "MATCH (c:IndustrySkillConcept) "
            "RETURN c.id AS id, c.name AS name, c.category AS category, "
            "c.embedding AS embedding")
        return get_graph().run(cypher)
    return get_graph().run(
        "MATCH (c:IndustrySkillConcept) "
        "WHERE c.tenant_id IS NULL OR c.tenant_id = 0 OR c.tenant_id = $tn "
        "RETURN c.id AS id, c.name AS name, c.category AS category, "
        "c.embedding AS embedding",
        tn=int(tenant_id))


def embed_texts(texts: list[str]) -> Optional[list[list[float]]]:
    """公开的批量向量入口（复核晋升时算新概念向量用）。

    与对齐查询共用同一个本地模型；返回 None 表示向量服务不可用，调用方必须
    显式失败，不能悄悄写一个没有向量的概念。
    """
    return _embed_texts(texts)


def resolve_texts(texts: list[str], *, tenant_id: Optional[int] = None,
                  threshold: Optional[float] = None) -> list[AlignmentResult]:
    """批量把课程技能文本对齐到标准概念。

    相似度 >= threshold（默认取 `settings.KGRAPH_ALIGN_THRESHOLD`）命中；
    无向量服务时降级为规范化精确匹配，并把 `degraded=True` + 原因写到每条结果上
    （命中与否都写）—— 任务结果靠它判断「这次对齐是不是降级跑完的」。
    """
    threshold = threshold if threshold is not None else settings.KGRAPH_ALIGN_THRESHOLD
    index = _get_concept_index(tenant_id)
    concepts = index.items
    if not concepts:
        reason = "静态概念库为空，未执行向量对齐"
        return [
            AlignmentResult(text=t, degraded=True, degrade_reason=reason)
            for t in texts
        ]
    if not index.has_embeddings:
        # 概念在、向量不在（导入时向量服务正好挂了）：维度校验和接口都正常，
        # 但相似度恒为 0 —— 必须显式标记，而不是让它看起来只是「没匹配上」
        reason = "静态概念库没有向量，请重新导入本体（向量服务可用后）"
        return [
            AlignmentResult(text=t, degraded=True, degrade_reason=reason)
            for t in texts
        ]

    embeddings = _embed_texts(texts)
    if embeddings is not None and len(embeddings) != len(texts):
        log.warning("对齐 embedding 数量不匹配：期望 %d，实际 %d",
                    len(texts), len(embeddings))
        embeddings = None
    results: list[AlignmentResult] = []
    top_k = max(1, int(settings.KGRAPH_VECTOR_INDEX_TOP_K))
    for index_no, text in enumerate(texts):
        result = AlignmentResult(text=text)
        if embeddings is not None:
            query = embeddings[index_no]
            scored = index.search(query, top_k=top_k)
            result.candidates = scored
            if scored and scored[0]["similarity"] >= threshold:
                best = scored[0]
                result.matched = True
                result.concept_id = best["concept_id"]
                result.concept_name = best["concept_name"]
                result.similarity = best["similarity"]
            elif scored:
                result.degrade_reason = (
                    f"最高相似度 {scored[0]['similarity']:.2f} "
                    f"未达阈值 {threshold:.2f}"
                )
        else:
            # 降级：规范化精确匹配（去空白/大小写），宁缺毋滥。
            # 这条链路以前是完全静默的，现在把原因带到结果与队列里。
            result.degraded = True
            result.degrade_reason = "向量服务不可用，已降级为精确名称匹配"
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
    """未命中的待审条目（含没有候选的）：绝不直接 MERGE 进静态层，防碎片化。"""
    return [
        {"text": r.text, "top_candidates": r.candidates,
         "degrade_reason": r.degrade_reason}
        for r in results
        if not r.matched
    ]


# ── 复核动作的图侧读写（通过候选 / 晋升新概念）────────────────────────────


class OntologyActionError(RuntimeError):
    """复核动作的领域错误：`status_code` 供接口层映射成 HTTP 状态码。"""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def concept_exists(concept_id: str, tenant_id: Optional[int] = None) -> bool:
    """概念是否存在（复核「通过」时校验候选 id）。

    传了 tenant_id 就只认「平台级 ∪ 本租户」：不能让别人租户的私有概念被本租户
    的复核动作关联上。
    """
    return bool(get_graph().run(
        "MATCH (c:IndustrySkillConcept {id: $cid}) "
        "WHERE $tn IS NULL OR c.tenant_id IS NULL OR c.tenant_id = 0 "
        "OR c.tenant_id = $tn "
        "RETURN c.id AS id LIMIT 1",
        cid=concept_id, tn=tenant_id))


def link_resolved_to(*, kp_node_id: str, concept_id: str, tenant_id: int,
                     task_id: str, similarity: float) -> bool:
    """给知识点补一条 RESOLVED_TO；知识点不在图里时返回 False。"""
    rows = get_graph().run(
        "MATCH (c:IndustrySkillConcept {id: $cid}) "
        "WHERE c.tenant_id IS NULL OR c.tenant_id = 0 OR c.tenant_id = $tn "
        "MATCH (k:KnowledgePoint {id: $kid, tenant_id: $tn}) "
        "MERGE (k)-[r:RESOLVED_TO]->(c) "
        "SET r.task_id=$task, r.tenant_id=$tn, r.similarity=$sim, "
        "r.source='review' "
        "RETURN k.id AS kid",
        cid=concept_id, kid=kp_node_id, tn=tenant_id,
        task=task_id, sim=similarity)
    return bool(rows)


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
