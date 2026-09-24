"""产教融合知识图谱子系统（重构版）。

架构（app/services/knowledge_graph/）：
- schema.py     Schema 白名单（11 Label / 11 Relationship，严格按规范）+ 约束语句
- store.py      Neo4j 主驱动 + SQLite Mock 降级 + 工厂（auto：Neo4j 可达则用，
                否则 Mock + warning，服务与导入主流程不受影响）
- seed_data.py  真实权威标准种子（人社部 / 教育部 1+X，来源见文件头注释）
- ontology.py   静态本体导入（幂等）+ 向量对齐桥梁（cosine >= 0.85）
- ingestion.py  动态层 ETL：LLM 抽取 -> 写锁规范写入（静态层只 MATCH）-> 幂等更新
- reasoning.py  防御性 Graph-RAG：OPTIONAL MATCH 证据链 + Gap + LLM 四段推理

对外入口：app/api/v1/endpoints/kgraph.py（推理/种子/浏览）与
knowledge.py 的文档图谱预览端点；导入流水线经 ingestion.build_for_task 挂在
enable_kg 后置任务上，失败独立兜底。
"""
from app.services.knowledge_graph.schema import (
    NODE_LABELS,
    RELATIONSHIP_TYPES,
    STATIC_LABELS,
    constraint_statements,
    safe_label,
    safe_relationship,
)
from app.services.knowledge_graph.store import (
    GraphError,
    GraphUnavailable,
    MockGraph,
    Neo4jGraph,
    get_graph,
    graph_status,
    reset_graph,
)

__all__ = [
    "NODE_LABELS", "RELATIONSHIP_TYPES", "STATIC_LABELS",
    "constraint_statements", "safe_label", "safe_relationship",
    "GraphError", "GraphUnavailable", "MockGraph", "Neo4jGraph",
    "get_graph", "graph_status", "reset_graph",
]
