"""全局宏观图谱的图存储（独立于微观 kgraph 的自有一套）。

- `GlobalNeo4jStore`：Neo4j 直连，只使用**本引擎专属标签**
  :KnowledgeCluster / :CommunityReport 与关系 PART_OF_COMMUNITY /
  HIERARCHY_PARENT——与微观引擎的 11 类标签零交集，图内天然隔离；
- `get_global_store()`：进程级单例，**只有 Neo4j 一种实现**，连不上直接抛
  `GlobalGraphUnavailable`，不再降级到假存储。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Optional

from app.core.config import settings

log = logging.getLogger(__name__)


class GlobalGraphError(RuntimeError):
    pass


class GlobalGraphUnavailable(GlobalGraphError):
    pass


CLUSTER_LABEL = "KnowledgeCluster"
REPORT_LABEL = "CommunityReport"
REL_PART_OF = "PART_OF_COMMUNITY"
REL_HIERARCHY = "HIERARCHY_PARENT"

ALERT_UNCOVERED = "uncovered_industry_skill"


# ═══════════════════════════════ Neo4j ═══════════════════════════════════


class GlobalNeo4jStore:
    driver_name = "neo4j"

    def __init__(self, *, uri: str = "", user: str = "", password: str = "",
                 database: str = ""):
        try:
            from neo4j import GraphDatabase
        except ImportError as exc:
            raise GlobalGraphUnavailable("未安装 neo4j 驱动") from exc
        self.uri = (uri or settings.NEO4J_URI).strip()
        self.database = (database or settings.NEO4J_DATABASE).strip() or None
        if not self.uri:
            raise GlobalGraphUnavailable("NEO4J_URI 未配置")
        try:
            self._driver = GraphDatabase.driver(
                self.uri, auth=((user or settings.NEO4J_USER),
                                (password or settings.NEO4J_PASSWORD)))
            self._driver.verify_connectivity()
        except Exception as exc:  # noqa: BLE001
            raise GlobalGraphUnavailable(f"Neo4j 不可达（{self.uri}）：{exc}") from exc
        self._ensure_constraints()

    def _ensure_constraints(self) -> None:
        for label in (CLUSTER_LABEL, REPORT_LABEL):
            self.run(
                f"CREATE CONSTRAINT IF NOT EXISTS FOR (n:{label}) "
                f"REQUIRE n.id IS UNIQUE")

    def run(self, cypher: str, **params) -> list[dict[str, Any]]:
        try:
            with self._driver.session(database=self.database) as session:
                return session.run(cypher, **params).data()
        except Exception as exc:  # noqa: BLE001
            raise GlobalGraphError(f"全局图谱 Cypher 失败：{exc}") from exc

    def upsert_cluster(self, *, tenant_id: int, cluster_id: int, name: str,
                       summary: str, document_count: int,
                       centroid_vector: Optional[list[float]],
                       alert: Optional[str] = None) -> None:
        self.run(
            f"MERGE (c:{CLUSTER_LABEL} {{id: $id}}) "
            "SET c.tenant_id=$t, c.name=$name, c.summary=$summary, "
            "c.document_count=$dc, c.centroid_vector=$cv, c.alert=$alert, "
            # cluster_id 要单独存一份整数：节点 id 是 `tenant{t}:cluster:{n}` 这种
            # 复合串，而读取侧（summarizer._existing_summary / build_community_hierarchy
            # 的 by_id）拿的是**整数簇号**去比对，只返回 id 会对不上
            "c.cluster_id=$cid",
            id=f"tenant{tenant_id}:cluster:{cluster_id}", t=tenant_id,
            name=name, summary=summary, dc=document_count,
            cv=centroid_vector or [], alert=alert, cid=cluster_id)

    def upsert_report(self, *, tenant_id: int, report_id: int, title: str,
                      findings: str, weakness_gap: str, level: int) -> None:
        self.run(
            f"MERGE (r:{REPORT_LABEL} {{id: $id}}) "
            "SET r.tenant_id=$t, r.title=$title, r.findings=$findings, "
            "r.weakness_gap=$gap, r.level=$level",
            id=f"tenant{tenant_id}:report:{report_id}", t=tenant_id,
            title=title, findings=findings, gap=weakness_gap, level=level)

    def link_cluster_report(self, *, tenant_id: int, cluster_id: int,
                            report_id: int) -> None:
        self.run(
            f"MATCH (c:{CLUSTER_LABEL} {{id: $cid}}) "
            f"MATCH (r:{REPORT_LABEL} {{id: $rid}}) "
            f"MERGE (c)-[:{REL_PART_OF}]->(r)",
            cid=f"tenant{tenant_id}:cluster:{cluster_id}",
            rid=f"tenant{tenant_id}:report:{report_id}")

    def link_report_parent(self, *, tenant_id: int, child_id: int,
                           parent_id: int) -> None:
        self.run(
            f"MATCH (a:{REPORT_LABEL} {{id: $aid}}) "
            f"MATCH (b:{REPORT_LABEL} {{id: $bid}}) "
            f"MERGE (a)-[:{REL_HIERARCHY}]->(b)",
            aid=f"tenant{tenant_id}:report:{child_id}",
            bid=f"tenant{tenant_id}:report:{parent_id}")

    def list_reports(self, *, tenant_id: int, level: Optional[int] = None,
                     keyword: str = "", limit: int = 50) -> list[dict]:
        where = ["r.tenant_id = $t"]
        params: dict[str, Any] = {"t": tenant_id, "limit": limit}
        if level is not None:
            where.append("r.level = $level")
            params["level"] = level
        if keyword:
            where.append("(r.title CONTAINS $kw OR r.findings CONTAINS $kw)")
            params["kw"] = keyword
        rows = self.run(
            f"MATCH (r:{REPORT_LABEL}) WHERE {' AND '.join(where)} "
            "RETURN r.id AS id, r.title AS title, r.findings AS findings, "
            "r.weakness_gap AS weakness_gap, r.level AS level LIMIT $limit",
            **params)
        return rows

    def list_clusters(self, *, tenant_id: int, keyword: str = "",
                      limit: int = 100) -> list[dict]:
        where = ["c.tenant_id = $t"]
        params: dict[str, Any] = {"t": tenant_id, "limit": limit}
        if keyword:
            where.append("(c.name CONTAINS $kw OR c.summary CONTAINS $kw)")
            params["kw"] = keyword
        return self.run(
            f"MATCH (c:{CLUSTER_LABEL}) WHERE {' AND '.join(where)} "
            "RETURN c.id AS id, c.cluster_id AS cluster_id, c.name AS name, "
            "c.summary AS summary, c.document_count AS document_count, "
            "c.alert AS alert LIMIT $limit",
            **params)

    def list_alerts(self, *, tenant_id: int) -> list[dict]:
        return self.run(
            f"MATCH (c:{CLUSTER_LABEL} {{tenant_id: $t, alert: $alert}}) "
            "RETURN c.id AS id, c.cluster_id AS cluster_id, c.name AS name, "
            "c.summary AS summary, c.document_count AS document_count, "
            "c.alert AS alert",
            t=tenant_id, alert=ALERT_UNCOVERED)

    def health(self) -> dict:
        try:
            rows = self.run(
                f"MATCH (n) WHERE (n:{CLUSTER_LABEL} OR n:{REPORT_LABEL}) "
                "RETURN count(n) AS nodes")
            return {"driver": self.driver_name, "ok": True,
                    "nodes": rows[0]["nodes"] if rows else 0}
        except Exception as exc:  # noqa: BLE001
            return {"driver": self.driver_name, "ok": False, "error": str(exc)}

    def close(self) -> None:
        try:
            self._driver.close()
        except Exception:  # noqa: BLE001
            pass


# ═══════════════════════════════ 工厂 ═════════════════════════════════════

_store: Optional[Any] = None
_unavailable_reason: Optional[str] = None
_lock = threading.Lock()


def get_global_store():
    """当前进程激活的全局图谱存储：**只有 Neo4j**。

    以前 Neo4j 连不上时会降级成 SQLite 假存储（`GLOBAL_KGRAPH_STORE_TYPE=auto`）。
    那条路已删除 —— 图库不可用就是部署没配好，直接抛 `GlobalGraphUnavailable`，
    不再拿假数据把「其实没连上」掩盖过去。
    """
    global _store, _unavailable_reason
    if _store is not None:
        return _store
    with _lock:
        if _store is not None:
            return _store
        try:
            _store = GlobalNeo4jStore()
        except GlobalGraphUnavailable as exc:
            _unavailable_reason = str(exc)
            log.error("全局图谱存储不可用（Neo4j）：%s", exc)
            raise
        _unavailable_reason = None
        return _store


def reset_global_store() -> None:
    global _store, _unavailable_reason
    with _lock:
        if _store is not None:
            try:
                _store.close()
            except Exception:  # noqa: BLE001
                pass
        _store = None
        _unavailable_reason = None
