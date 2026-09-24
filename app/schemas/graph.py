"""知识图谱相关响应 Schema。"""
from typing import Any, Optional

from pydantic import BaseModel


class GraphNodeOut(BaseModel):
    """图谱节点（可视化与调试接口共用）。"""

    uid: str
    label: str
    name: str
    properties: dict[str, Any] = {}


class GraphEdgeOut(BaseModel):
    """图谱关系：source/target 是节点 uid。"""

    source: str
    target: str
    type: str
    properties: dict[str, Any] = {}


class TaskGraphResponse(BaseModel):
    """某份导入任务抽取出的知识图谱（GET /knowledge/{kb}/import-tasks/{task}/graph）。"""

    task_id: str
    kb_id: int
    filename: str
    nodes: list[GraphNodeOut]
    edges: list[GraphEdgeOut]
    # 任务结果里的 kg 摘要（状态/数量/模型）；未开启或旧任务为 None
    kg: Optional[dict[str, Any]] = None


class KbGraphResponse(BaseModel):
    """一个知识库的知识图谱（GET /knowledge/{kb}/graph）。"""

    kb_id: int
    nodes: list[GraphNodeOut]
    edges: list[GraphEdgeOut]


class GraphStoreStatusResponse(BaseModel):
    """图存储后端状态：配置了什么、实际在用什么、有没有降级。"""

    configured_type: str
    active_backend: str
    neo4j_enabled: bool
    degraded_reason: Optional[str] = None
    ok: bool
    detail: dict[str, Any] = {}


class MockNodeItem(BaseModel):
    """调试接口里的一个节点条目。"""

    uid: str
    label: str
    name: str
    properties: dict[str, Any] = {}
    kb_id: Optional[int] = None
    # 有多少份文档抽到过这个实体（合并去重之后的全局计数）
    doc_count: int = 0


class MockNodeListResponse(BaseModel):
    """GET /api/v1/graph/mock/nodes：无 Neo4j 环境下验证抽取结果用。"""

    backend: str
    items: list[MockNodeItem]
    total: int
    page: int
    page_size: int
