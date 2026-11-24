"""图存储：Neo4j 驱动（与旧实现彻底解耦的重写）。

- `Neo4jGraph`：官方驱动，约束/索引初始化（模块 1），所有查询带租户过滤；
- `get_graph()`：进程级单例。**只有 Neo4j 一种实现**，连不上直接抛
  `GraphUnavailable`，不再降级到假存储。

租户隔离：节点/关系都带 tenant_id 属性；所有读取路径强制过滤。
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Optional

from app.core.config import settings
from app.services.knowledge_graph.schema import constraint_statements

log = logging.getLogger(__name__)


class GraphError(RuntimeError):
    """图存储操作失败（上层兜底，绝不打断导入主流程）。"""


class GraphUnavailable(GraphError):
    """图库不可用（未配置 / 连不上 / 驱动缺失）。"""


# 驱动可能从连接池里取到服务端/网络已经断开的连接：第一次失败后换一条连接
# 重试一次即可恢复。当前图谱写入都是 MERGE / DELETE 的幂等语句，重试不会产生重复数据。
_TRANSIENT_CONNECTION_MESSAGES = (
    "defunct connection",
    "failed to read from defunct connection",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "service unavailable",
    "session expired",
)


def _is_transient_connection_error(exc: Exception) -> bool:
    try:
        from neo4j.exceptions import ServiceUnavailable, SessionExpired

        if isinstance(exc, (ServiceUnavailable, SessionExpired)):
            return True
    except ImportError:
        pass
    text = str(exc).lower()
    return any(message in text for message in _TRANSIENT_CONNECTION_MESSAGES)


# ═══════════════════════════════ Neo4j 驱动 ═══════════════════════════════


class Neo4jGraph:
    driver_name = "neo4j"

    def __init__(self, *, uri: str = "", user: str = "", password: str = "",
                 database: str = ""):
        try:
            from neo4j import GraphDatabase
        except ImportError as exc:
            raise GraphUnavailable("未安装 neo4j 驱动（pip install neo4j）") from exc
        self.uri = (uri or settings.NEO4J_URI).strip()
        self.database = (database or settings.NEO4J_DATABASE).strip() or None
        if not self.uri:
            raise GraphUnavailable("NEO4J_URI 未配置")
        try:
            self._driver = GraphDatabase.driver(
                self.uri,
                auth=((user or settings.NEO4J_USER), (password or settings.NEO4J_PASSWORD)),
            )
            self._driver.verify_connectivity()
        except Exception as exc:  # noqa: BLE001
            raise GraphUnavailable(f"Neo4j 不可达（{self.uri}）：{exc}") from exc
        self.init_constraints()

    # ── 模块 1：约束与索引初始化（幂等）──────────────────────────────────

    def init_constraints(self) -> dict[str, int]:
        created = {"unique_id": 0, "name_index": 0, "tenant_index": 0}
        with self._driver.session(database=self.database) as session:
            for kind, cypher in constraint_statements():
                try:
                    session.run(cypher)
                    created[kind] = created.get(kind, 0) + 1
                except Exception:  # noqa: BLE001 - 单条失败不拦整体
                    log.warning("图谱约束执行失败：%s", cypher, exc_info=True)
        log.info("图谱约束初始化完成：%s", created)
        return created

    # ── 执行入口 ─────────────────────────────────────────────────────────

    def run(self, cypher: str, **params) -> list[dict[str, Any]]:
        """执行只读/参数化写语句，返回 data() 列表。异常转 GraphError。"""
        last_error: Optional[Exception] = None
        for attempt in range(2):
            try:
                with self._driver.session(database=self.database) as session:
                    return session.run(cypher, **params).data()
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt == 0 and _is_transient_connection_error(exc):
                    log.warning(
                        "Neo4j 连接已失效，丢弃池连接后重试一次：%s", exc
                    )
                    continue
                break
        raise GraphError(f"Cypher 执行失败：{last_error}") from last_error

    def all_nodes(self, *, tenant_id: Optional[int] = None,
                  label: Optional[str] = None, limit: int = 500) -> list[dict]:
        """租户内节点平铺（可视化/预览/推理兜底共用）。embedding 不外发。

        可见范围 = **平台级（tenant_id=0）∪ 本租户**。平台级是权威标准 / 公共
        概念（任何租户都能看到）；非 0 的词条是租户自定义，只对创建它的租户可见。
        以前这里对静态层「全平台豁免过滤」，一旦开放租户自定义词条，A 校的私有
        岗位/概念就会出现在 B 校的图谱里，所以静态层也必须按 tenant_id 收口。

        升级说明：历史静态节点上的 tenant_id 是「谁先灌的」，需要跑一次
        `POST /kgraph/ontology/publish` 把它归一成 0，否则只有首个租户看得到。
        """
        where: list[str] = []
        params: dict[str, Any] = {"limit": limit}
        if tenant_id is not None:
            where.append(
                "(n.tenant_id = $t OR coalesce(n.tenant_id, 0) = 0)")
            params["t"] = tenant_id
        if label:
            from app.services.knowledge_graph.schema import safe_label

            where.append(f"n:{safe_label(label)}")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        rows = self.run(
            f"MATCH (n) {clause} RETURN labels(n)[0] AS label, n.id AS id, "
            "properties(n) AS props LIMIT $limit", **params)
        return [
            {"label": r["label"], "id": r["id"],
             **{k: v for k, v in (r["props"] or {}).items() if k != "embedding"}}
            for r in rows
        ]

    def all_rels(self, *, tenant_id: Optional[int] = None, limit: int = 1000) -> list[dict]:
        """租户内关系平铺：source/target 为 `Label:id` 形式。

        可见范围同样收口到「平台级 0 ∪ 本租户」。以前静态关系（MANDATES /
        QUALIFIES / ALIGNS_WITH）按**关系类型**豁免过滤 —— 那在只有一份平台词表
        时没问题，但租户自定义词条的 `ALIGNS_WITH` 也是这个类型，会被所有租户
        读到。现在只看关系上的 tenant_id，不再看类型。
        """
        where = ""
        params: dict[str, Any] = {"limit": limit}
        if tenant_id is not None:
            where = "WHERE (r.tenant_id = $t OR coalesce(r.tenant_id, 0) = 0)"
            params["t"] = tenant_id
        rows = self.run(
            f"MATCH (a)-[r]->(b) {where} "
            "RETURN labels(a)[0] + ':' + a.id AS source, "
            "labels(b)[0] + ':' + b.id AS target, type(r) AS type, "
            "properties(r) AS props LIMIT $limit",
            **params)
        return [
            {"source": r["source"], "target": r["target"], "type": r["type"],
             **(r["props"] or {})}
            for r in rows
        ]

    def delete_rels_by_provenance(self, *, task_id: str) -> int:
        """删除某任务 provenance 的关系与孤立节点（幂等）。"""
        rows = self.run(
            "MATCH ()-[r {task_id: $t}]->() DELETE r RETURN count(r) AS c", t=task_id)
        removed = rows[0]["c"] if rows else 0
        self.run(
            "MATCH (n) WHERE n.task_id = $t AND NOT (n)--() "
            "AND NOT 'IndustrySkillConcept' IN labels(n) "
            "AND NOT 'IndustryStandard' IN labels(n) "
            "AND NOT 'JobRole' IN labels(n) "
            "AND NOT 'RequiredSkill' IN labels(n) DELETE n", t=task_id)
        return removed

    def health(self) -> dict[str, Any]:
        try:
            self._driver.verify_connectivity()
            counts = self.run(
                "MATCH (n) RETURN count(n) AS nodes, "
                "count{ ()-[]->() } AS rels"
            )
            return {"driver": self.driver_name, "ok": True,
                    "nodes": counts[0]["nodes"] if counts else 0,
                    "rels": counts[0]["rels"] if counts else 0}
        except Exception as exc:  # noqa: BLE001
            return {"driver": self.driver_name, "ok": False, "error": str(exc)}

    def close(self) -> None:
        try:
            self._driver.close()
        except Exception:  # noqa: BLE001
            pass


# ═══════════════════════════════ 工厂 ═════════════════════════════════════

_graph: Optional[Any] = None
_unavailable_reason: Optional[str] = None
_lock = threading.Lock()


def get_graph():
    """当前进程激活的图存储：**只有 Neo4j**。

    以前这里在 Neo4j 连不上时会静默降级成 SQLite 假实现，还配了个
    `KGRAPH_STORE_TYPE=auto|neo4j|mock` 开关。那条路已删除 —— 图库连不上就是
    部署没配好，直接抛 `GraphUnavailable` 让调用方看见，不再拿一份假数据把
    「其实没连上」掩盖过去（`/kgraph/health` 会如实报 ok=false）。
    """
    global _graph, _unavailable_reason
    if _graph is not None:
        return _graph
    with _lock:
        if _graph is not None:
            return _graph
        try:
            _graph = Neo4jGraph()
        except GraphUnavailable as exc:
            _unavailable_reason = str(exc)
            log.error("图谱存储不可用（Neo4j）：%s", exc)
            raise
        _unavailable_reason = None
        log.info("图谱存储：Neo4j（%s）", settings.NEO4J_URI)
        return _graph


def reset_graph() -> None:
    global _graph, _unavailable_reason
    with _lock:
        if _graph is not None:
            try:
                _graph.close()
            except Exception:  # noqa: BLE001
                pass
        _graph = None
        _unavailable_reason = None


def graph_status() -> dict:
    """图存储状态。Neo4j 不可用时如实报 ok=false，**不抛异常**（健康检查要能返回）。"""
    try:
        store = get_graph()
    except GraphUnavailable as exc:
        return {
            "configured_type": "neo4j",
            "active_driver": "unavailable",
            "degraded_reason": str(exc),
            "driver": "unavailable",
            "ok": False,
            "error": str(exc),
        }
    return {
        "configured_type": "neo4j",
        "active_driver": store.driver_name,
        "degraded_reason": _unavailable_reason,
        **store.health(),
    }
