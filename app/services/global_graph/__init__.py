"""全局宏观洞察图谱引擎（Global GraphRAG）。

与微观技能差距引擎（app/services/knowledge_graph，/api/v1/kgraph/*）
**完全独立并存**：独立目录、独立配置段、独立工作区与图存储、独立路由。
互不引用、互不影响。

模块地图：
- pipeline.py    模块1：去噪 / L2 归一化 / MiniBatchKMeans 流式 partial_fit /
                 centroids.npy 持久化 / 簇文件归档
- store.py       独立图存储（Neo4j 新标签 :KnowledgeCluster/:CommunityReport；
                 Mock 为独立 SQLite 文件——与微观图谱双隔离）
- summarizer.py  模块2：簇摘要（哈希跳过）+ 层次社区报告（3 级
                 HIERARCHY_PARENT）；模块3：增量分流（>=0.85 归簇 /
                 <0.85 新簇 + uncovered_industry_skill 预警）
- reasoning.py   模块4：宏观问答 Map-Reduce（并行加载社区报告 -> LLM 战略诊断）
"""
from app.services.global_graph.pipeline import (
    archive_clusters,
    assign_clusters,
    cluster_content,
    denoise_chunks,
    fit_streaming,
    l2_normalize,
    load_centroids,
)
from app.services.global_graph.store import (
    ALERT_UNCOVERED,
    GlobalGraphError,
    GlobalGraphUnavailable,
    get_global_store,
    reset_global_store,
)

__all__ = [
    "archive_clusters", "assign_clusters", "cluster_content", "denoise_chunks",
    "fit_streaming", "l2_normalize", "load_centroids",
    "ALERT_UNCOVERED", "GlobalGraphError", "GlobalGraphUnavailable",
    "get_global_store", "reset_global_store",
]
