"""全局宏观图谱引擎（Global GraphRAG）——聚类降维流水线（模块 1）。

与微观技能差距引擎（app/services/knowledge_graph）**完全独立**：独立目录、
独立命名空间、独立工作区与存储，互不引用。

数学规范（强制）：
- 语义聚类基于余弦相似度，但 MiniBatchKMeans 只算欧氏距离。向量在进入
  拟合前必须 `sklearn.preprocessing.normalize(X, norm="l2", axis=1)` 归一为
  单位模长，利用恒等式 d(u,v)^2 = 2 - 2·cos(θ) 使欧氏距离数学等价于余弦；
- 内存安全：语料以批次生成器流式消费（每批 GLOBAL_KGRAPH_BATCH_SIZE 条，
  1000~5000 区间），`kmeans.partial_fit(batch)` 增量更新中心，
  严禁一次性加载全量向量。

产物（落在 GLOBAL_KGRAPH_WORKSPACE 工作区）：
- centroids.npy：K×D 聚类中心矩阵（增量分流与新簇扩展都复用它）；
- cluster_{id}.txt：按中心分配归档的簇文本（Map 阶段的摘要原料）。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterator, Optional

import numpy as np

from app.core.config import settings

log = logging.getLogger(__name__)

# ── 轻量去噪：教学大纲里的非业务套话与结构噪声 ────────────────────────────

STOP_PHRASES: tuple[str, ...] = (
    "教学目标", "课程简介", "课程基本信息", "学时分配", "考核方式", "参考教材",
    "教学内容与要求", "目录", "第一章", "第二章", "参考文献", "修订说明",
    "教学大纲", "实验指导书", "成绩评定", "先修课程", "适用专业",
)
MIN_TEXT_CHARS = 30  # 短于这个长度的切片基本是标题/页眉，无聚类价值


def denoise_chunks(chunks: list[str], *,
                   min_chars: int = MIN_TEXT_CHARS) -> list[str]:
    """去噪：去空白、过滤套话主导与极短文本（保留语义实质切片）。

    `min_chars` 可放宽：导入链路喂进来的是 LLM 抽取出的**课程名 + 知识点**，
    本来就是清洗过的干净数据，短条目（「Web前端开发；知识点：Vue组件化开发」）
    是正常内容 —— 按教学大纲那套 30 字闸门会把它们整条丢掉，等于什么都没喂。
    """
    kept: list[str] = []
    for raw in chunks:
        text = (raw or "").strip()
        if len(text) < min_chars:
            continue
        # 套话占比过高（去套话后所剩无几）视为结构噪声
        stripped = text
        for phrase in STOP_PHRASES:
            stripped = stripped.replace(phrase, "")
        if len(stripped.strip()) < max(1, min_chars // 2):
            continue
        kept.append(text)
    return kept


def embed_texts(texts: list[str]) -> list[list[float]]:
    """宏观图谱的文本向量化：全局共享、没有知识库上下文，固定用本地 bge-m3。

    与微观图谱「按知识库选模型」不同 —— 全局图谱是跨课程/跨专业的整体视图，
    它的向量与聚类中心必须始终出自同一个模型，否则某个库换了模型档位之后，
    既有中心就与新的文本向量不在一个空间，分流与预警会静默失真。
    """
    from app.services import embedding_router
    from app.services.embedding_client import local_model_config

    return embedding_router.embed_texts(texts, local_model_config())


def l2_normalize(matrix: Any) -> Any:
    """单位模长归一（数学等价性的核心步骤，禁止省略）。"""
    from sklearn.preprocessing import normalize

    return normalize(np.asarray(matrix, dtype=np.float32), norm="l2", axis=1)


def workspace_dir(tenant_id: int) -> Path:
    """该租户的工作区目录（聚类中心 / 簇文件 / 哈希登记都落在它下面）。

    **必须按租户分目录**：以前是全租户共用一个 `GLOBAL_KGRAPH_WORKSPACE`，
    而图里的 `:KnowledgeCluster` / `:CommunityReport` 节点是按租户存的 ——
    租户 A 一次 `/build` 就会把聚类中心换成 A 的语料拟合出来的，租户 B 再
    `/ingest` 就拿着 A 的中心给自己分流，两边对不上还没人发现。
    """
    root = Path(settings.GLOBAL_KGRAPH_WORKSPACE) / f"tenant_{int(tenant_id)}"
    root = root if root.is_absolute() else Path(__file__).resolve().parents[3] / root
    root.mkdir(parents=True, exist_ok=True)
    return root


def centroids_path(tenant_id: int) -> Path:
    return workspace_dir(tenant_id) / "centroids.npy"


def cluster_file_path(tenant_id: int, cluster_id: int) -> Path:
    return workspace_dir(tenant_id) / f"cluster_{cluster_id}.txt"


def iter_batches(items: list[Any], batch_size: int) -> Iterator[list[Any]]:
    """批次生成器：全流程唯一的语料消费方式（内存红线）。"""
    size = max(1, int(batch_size))
    for start in range(0, len(items), size):
        yield items[start : start + size]


def resolve_k(sample_count: int, configured: Optional[int] = None) -> int:
    """簇数自适应：数据不足时收缩，避免空簇泛滥。"""
    k = int(configured or settings.GLOBAL_KGRAPH_NUM_CLUSTERS)
    return max(2, min(k, sample_count // 5 + 1))


def fit_streaming(
    embeddings: Any,
    *,
    tenant_id: int,
    k: Optional[int] = None,
    batch_size: Optional[int] = None,
) -> dict[str, Any]:
    """流式拟合：L2 归一 -> 分批 partial_fit -> 中心持久化（落本租户工作区）。

    embeddings: (N, D) 原始向量（未归一）。返回 {k, dim, batches, inertia}。
    """
    from sklearn.cluster import MiniBatchKMeans

    matrix = np.asarray(embeddings, dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[0] == 0:
        raise ValueError("聚类输入为空或不是二维矩阵")
    unit = l2_normalize(matrix)
    k = resolve_k(unit.shape[0], k)
    model = MiniBatchKMeans(
        n_clusters=k, random_state=42, n_init="auto", batch_size=256,
    )
    size = batch_size or settings.GLOBAL_KGRAPH_BATCH_SIZE
    batches = 0
    for batch in iter_batches(unit, size):
        model.partial_fit(np.asarray(batch, dtype=np.float32))
        batches += 1
    centroids = l2_normalize(model.cluster_centers_)
    np.save(centroids_path(tenant_id), centroids.astype(np.float32))
    log.info("全局聚类拟合完成：tenant=%s K=%d dim=%d batches=%d（中心已持久化 %s）",
             tenant_id, k, unit.shape[1], batches, centroids_path(tenant_id))
    return {
        "k": k, "dim": int(unit.shape[1]), "batches": batches,
        "inertia": float(model.inertia_),
        "centroids": centroids,
    }


def load_centroids(tenant_id: int) -> Optional[np.ndarray]:
    path = centroids_path(tenant_id)
    if not path.is_file():
        return None
    return np.load(path).astype(np.float32)


def assign_clusters(unit_vectors: Any, centroids: Any) -> tuple[Any, Any]:
    """分配：单位向量 × 中心矩阵的点积即余弦相似度，argmax 归簇。

    返回 (labels, best_similarity)。
    """
    unit = l2_normalize(np.asarray(unit_vectors, dtype=np.float32))
    centers = l2_normalize(np.asarray(centroids, dtype=np.float32))
    similarity = unit @ centers.T  # (N, K) 余弦矩阵
    labels = np.argmax(similarity, axis=1)
    best = similarity[np.arange(len(labels)), labels]
    return labels, best


def archive_clusters(tenant_id: int, texts: list[str],
                     labels: Any) -> dict[int, list[str]]:
    """簇文件归档（覆盖式重写：以本次全量分配为准），落在本租户工作区。"""
    buckets: dict[int, list[str]] = {}
    for text, label in zip(texts, np.asarray(labels).tolist()):
        buckets.setdefault(int(label), []).append(text)
    for cluster_id, members in buckets.items():
        cluster_file_path(tenant_id, cluster_id).write_text(
            "\n\n".join(members), encoding="utf-8"
        )
    return buckets


def cluster_content(tenant_id: int, cluster_id: int) -> str:
    path = cluster_file_path(tenant_id, cluster_id)
    return path.read_text(encoding="utf-8") if path.is_file() else ""
