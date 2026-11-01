"""知识图谱相关响应 Schema。"""
from typing import Any, Optional

from pydantic import BaseModel, field_validator

from app.schemas.import_task import _sanitize_graph_section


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

    @field_validator("kg")
    @classmethod
    def _strip_graph_internal_errors(cls, value: Optional[dict[str, Any]]):
        """图谱预览接口同样不能把 Neo4j 地址 / Cypher 回传给用户。"""
        return _sanitize_graph_section(value)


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
