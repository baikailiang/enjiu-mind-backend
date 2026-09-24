"""全局宏观图谱的图存储（独立于微观 kgraph 的自有一套）。

- `GlobalNeo4jStore`：Neo4j 直连，只使用**本引擎专属标签**
  :KnowledgeCluster / :CommunityReport 与关系 PART_OF_COMMUNITY /
  HIERARCHY_PARENT——与微观引擎的 11 类标签零交集，图内天然隔离；
- `GlobalMockStore`：独立 SQLite 文件（工作区下 global_graph.db），
  与微观 Mock 图库完全不同的文件；
- `get_global_store()`：GLOBAL_KGRAPH_STORE_TYPE=auto —— Neo4j 可达用之，
  否则降级 Mock + warning（服务与两套图谱互不影响）。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from pathlib import Path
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
            "c.document_count=$dc, c.centroid_vector=$cv, c.alert=$alert",
            id=f"tenant{tenant_id}:cluster:{cluster_id}", t=tenant_id,
            name=name, summary=summary, dc=document_count,
            cv=centroid_vector or [], alert=alert)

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
            "RETURN c.id AS id, c.name AS name, c.summary AS summary, "
            "c.document_count AS document_count, c.alert AS alert LIMIT $limit",
            **params)

    def list_alerts(self, *, tenant_id: int) -> list[dict]:
        return self.run(
            f"MATCH (c:{CLUSTER_LABEL} {{tenant_id: $t, alert: $alert}}) "
            "RETURN c.id AS id, c.name AS name, c.summary AS summary, "
            "c.document_count AS document_count",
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


# ═══════════════════════════════ SQLite Mock ═════════════════════════════

_MOCK_SCHEMA = """
CREATE TABLE IF NOT EXISTS gk_nodes (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, tenant_id INTEGER NOT NULL,
    props TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_gk_nodes_tenant ON gk_nodes(tenant_id, label);
CREATE TABLE IF NOT EXISTS gk_rels (
    src TEXT NOT NULL, dst TEXT NOT NULL, type TEXT NOT NULL,
    tenant_id INTEGER NOT NULL, props TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (src, dst, type)
);
"""


class GlobalMockStore:
    driver_name = "mock"

    def __init__(self, db_path: Optional[str] = None):
        raw = Path(db_path or (Path(settings.GLOBAL_KGRAPH_WORKSPACE) / "global_graph.db"))
        self.db_path = raw if raw.is_absolute() else Path(__file__).resolve().parents[3] / raw
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        conn = self._conn()
        conn.executescript(_MOCK_SCHEMA)
        conn.commit()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn = conn
        return conn

    def _upsert(self, label: str, node_id: str, tenant_id: int, props: dict) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO gk_nodes (id, label, tenant_id, props) VALUES (?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET props=excluded.props",
            (node_id, label, tenant_id, json.dumps(props, ensure_ascii=False)))
        conn.commit()

    def _link(self, src: str, dst: str, rel: str, tenant_id: int) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO gk_rels (src, dst, type, tenant_id, props) VALUES (?,?,?,?,?) "
            "ON CONFLICT(src, dst, type) DO UPDATE SET props=excluded.props",
            (src, dst, rel, tenant_id, "{}"))
        conn.commit()

    def upsert_cluster(self, *, tenant_id: int, cluster_id: int, name: str,
                       summary: str, document_count: int,
                       centroid_vector: Optional[list[float]],
                       alert: Optional[str] = None) -> None:
        self._upsert(CLUSTER_LABEL, f"tenant{tenant_id}:cluster:{cluster_id}",
                     tenant_id,
                     {"cluster_id": cluster_id, "name": name, "summary": summary,
                      "document_count": document_count, "alert": alert})

    def upsert_report(self, *, tenant_id: int, report_id: int, title: str,
                      findings: str, weakness_gap: str, level: int) -> None:
        self._upsert(REPORT_LABEL, f"tenant{tenant_id}:report:{report_id}",
                     tenant_id,
                     {"title": title, "findings": findings,
                      "weakness_gap": weakness_gap, "level": level})

    def link_cluster_report(self, *, tenant_id: int, cluster_id: int,
                            report_id: int) -> None:
        self._link(f"tenant{tenant_id}:cluster:{cluster_id}",
                   f"tenant{tenant_id}:report:{report_id}", REL_PART_OF, tenant_id)

    def link_report_parent(self, *, tenant_id: int, child_id: int,
                           parent_id: int) -> None:
        self._link(f"tenant{tenant_id}:report:{child_id}",
                   f"tenant{tenant_id}:report:{parent_id}", REL_HIERARCHY, tenant_id)

    def _nodes(self, label: str, tenant_id: int, keyword: str, limit: int,
               keys: tuple[str, ...]) -> list[dict]:
        conn = self._conn()
        rows = conn.execute(
            "SELECT id, props FROM gk_nodes WHERE label=? AND tenant_id=? LIMIT ?",
            (label, tenant_id, limit)).fetchall()
        out = []
        for row in rows:
            props = json.loads(row["props"])
            if keyword and not any(
                    keyword in str(props.get(k) or "") for k in ("name", "title",
                                                                 "summary", "findings")):
                continue
            out.append({"id": row["id"], **{k: props.get(k) for k in keys}})
        return out

    def list_reports(self, *, tenant_id: int, level: Optional[int] = None,
                     keyword: str = "", limit: int = 50) -> list[dict]:
        rows = self._nodes(REPORT_LABEL, tenant_id, keyword, limit,
                           ("title", "findings", "weakness_gap", "level"))
        if level is not None:
            rows = [r for r in rows if r.get("level") == level]
        return rows

    def list_clusters(self, *, tenant_id: int, keyword: str = "",
                      limit: int = 100) -> list[dict]:
        return self._nodes(CLUSTER_LABEL, tenant_id, keyword, limit,
                           ("cluster_id", "name", "summary", "document_count",
                            "alert"))

    def list_alerts(self, *, tenant_id: int) -> list[dict]:
        return [c for c in self.list_clusters(tenant_id=tenant_id, limit=1000)
                if c.get("alert") == ALERT_UNCOVERED]

    def health(self) -> dict:
        try:
            conn = self._conn()
            nodes = conn.execute("SELECT COUNT(*) AS c FROM gk_nodes").fetchone()["c"]
            rels = conn.execute("SELECT COUNT(*) AS c FROM gk_rels").fetchone()["c"]
            return {"driver": self.driver_name, "ok": True, "nodes": nodes,
                    "rels": rels, "db_path": str(self.db_path)}
        except sqlite3.Error as exc:
            return {"driver": self.driver_name, "ok": False, "error": str(exc)}

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


# ═══════════════════════════════ 工厂 ═════════════════════════════════════

_store: Optional[Any] = None
_degraded: Optional[str] = None
_lock = threading.Lock()


def get_global_store():
    global _store, _degraded
    if _store is not None:
        return _store
    with _lock:
        if _store is not None:
            return _store
        kind = settings.GLOBAL_KGRAPH_STORE_TYPE.strip().lower()
        if kind in ("neo4j", "auto"):
            try:
                _store = GlobalNeo4jStore()
                return _store
            except GlobalGraphUnavailable as exc:
                if kind == "neo4j":
                    raise
                _degraded = str(exc)
                log.warning("全局图谱降级 Mock 存储：%s", exc)
        _store = GlobalMockStore()
        return _store


def reset_global_store() -> None:
    global _store, _degraded
    with _lock:
        if _store is not None:
            try:
                _store.close()
            except Exception:  # noqa: BLE001
                pass
        _store = None
        _degraded = None
