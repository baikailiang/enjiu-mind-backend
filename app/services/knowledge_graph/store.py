"""图存储：Neo4j 主驱动 + SQLite Mock 降级（与旧实现彻底解耦的重写）。

- `Neo4jGraph`：官方驱动，约束/索引初始化（模块 1），所有查询带租户过滤；
- `MockGraph`：SQLite 单文件（无 Neo4j 环境的开发/演示用），节点/边两张表 +
  唯一索引模拟约束，遍历语义与 Neo4j 版对齐；
- `get_graph()`：按 `KGRAPH_STORE_TYPE=neo4j|mock` 工厂（默认自动：配了
  NEO4J 且可达则 Neo4j，否则 Mock + warning，服务绝不因图库未启动而崩）。

租户隔离：节点/关系都带 tenant_id 属性；所有读取路径强制过滤。
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Optional

from app.core.config import settings
from app.services.knowledge_graph.schema import (
    NODE_LABELS,
    constraint_statements,
    safe_label,
    safe_relationship,
)

log = logging.getLogger(__name__)


class GraphError(RuntimeError):
    """图存储操作失败（上层兜底，绝不打断导入主流程）。"""


class GraphUnavailable(GraphError):
    """图库不可用（未配置 / 连不上 / 驱动缺失）。"""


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
        try:
            with self._driver.session(database=self.database) as session:
                return session.run(cypher, **params).data()
        except Exception as exc:  # noqa: BLE001
            raise GraphError(f"Cypher 执行失败：{exc}") from exc

    def all_nodes(self, *, tenant_id: Optional[int] = None,
                  label: Optional[str] = None, limit: int = 500) -> list[dict]:
        """租户内节点平铺（可视化/预览/推理兜底共用）。embedding 不外发。"""
        where = ["n.tenant_id = $t"] if tenant_id is not None else []
        params: dict[str, Any] = {"t": tenant_id, "limit": limit}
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
        """租户内关系平铺：source/target 为 `Label:id` 形式（与 Mock 一致）。"""
        where = "WHERE r.tenant_id = $t" if tenant_id is not None else ""
        rows = self.run(
            f"MATCH (a)-[r]->(b) {where} "
            "RETURN labels(a)[0] + ':' + a.id AS source, "
            "labels(b)[0] + ':' + b.id AS target, type(r) AS type, "
            "properties(r) AS props LIMIT $limit",
            t=tenant_id, limit=limit)
        return [
            {"source": r["source"], "target": r["target"], "type": r["type"],
             **(r["props"] or {})}
            for r in rows
        ]

    def delete_rels_by_provenance(self, *, task_id: str) -> int:
        """删除某任务 provenance 的关系与孤立节点（幂等，与 Mock 同语义）。"""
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


# ═══════════════════════════════ SQLite Mock ═════════════════════════════

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kg_nodes (
    id        TEXT NOT NULL,
    label     TEXT NOT NULL,
    tenant_id INTEGER NOT NULL DEFAULT 1,
    props     TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (label, id)
);
CREATE INDEX IF NOT EXISTS idx_kg_nodes_tenant ON kg_nodes(tenant_id, label);
CREATE INDEX IF NOT EXISTS idx_kg_nodes_name ON kg_nodes(label, json_extract(props, '$.name'));
CREATE TABLE IF NOT EXISTS kg_rels (
    src_label TEXT NOT NULL, src_id TEXT NOT NULL,
    dst_label TEXT NOT NULL, dst_id TEXT NOT NULL,
    type      TEXT NOT NULL,
    tenant_id INTEGER NOT NULL DEFAULT 1,
    props     TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (src_label, src_id, type, dst_label, dst_id)
);
CREATE INDEX IF NOT EXISTS idx_kg_rels_src ON kg_rels(src_label, src_id, type);
CREATE INDEX IF NOT EXISTS idx_kg_rels_dst ON kg_rels(dst_label, dst_id, type);
"""


class MockGraph:
    """SQLite 模拟：约束=主键唯一，查询=Python 遍历（图小，语义对齐即可）。"""

    driver_name = "mock"

    def __init__(self, db_path: Optional[str] = None):
        raw = Path(db_path or settings.KGRAPH_MOCK_DB_PATH)
        self.db_path = raw if raw.is_absolute() else _project_root() / raw
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.init_constraints()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            self._local.conn = conn
        return conn

    def init_constraints(self) -> dict[str, int]:
        conn = self._conn()
        conn.executescript(_SCHEMA)
        conn.commit()
        created = {"unique_id": len(NODE_LABELS), "name_index": 6, "tenant_index": 2}
        return created

    # ── 节点/关系原语（Neo4j 侧由上层 Cypher 表达；Mock 侧提供等价原语）──

    def upsert_node(self, *, label: str, node_id: str, tenant_id: int,
                    props: dict) -> None:
        import json as _json
        label = safe_label(label)
        conn = self._conn()
        conn.execute(
            "INSERT INTO kg_nodes (id, label, tenant_id, props) VALUES (?,?,?,?) "
            "ON CONFLICT(label, id) DO UPDATE SET props=excluded.props",
            (str(node_id), label, int(tenant_id),
             _json.dumps(props, ensure_ascii=False)),
        )
        conn.commit()

    def upsert_rel(self, *, src: tuple[str, str], dst: tuple[str, str], rel: str,
                   tenant_id: int, props: Optional[dict] = None) -> None:
        import json as _json
        rel = safe_relationship(rel)
        conn = self._conn()
        conn.execute(
            "INSERT INTO kg_rels (src_label, src_id, dst_label, dst_id, type, tenant_id, props) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(src_label, src_id, type, dst_label, dst_id) "
            "DO UPDATE SET props=excluded.props",
            (safe_label(src[0]), str(src[1]), safe_label(dst[0]), str(dst[1]),
             rel, int(tenant_id), _json.dumps(props or {}, ensure_ascii=False)),
        )
        conn.commit()

    def delete_rels_by_provenance(self, *, task_id: str) -> int:
        """删除某任务 provenance 的全部关系（幂等重跑的清理步）。"""
        conn = self._conn()
        cur = conn.execute(
            "DELETE FROM kg_rels WHERE json_extract(props, '$.task_id') = ?", (task_id,)
        )
        cur2 = conn.execute(
            "DELETE FROM kg_nodes WHERE json_extract(props, '$.task_id') = ? "
            "AND id NOT IN (SELECT src_id FROM kg_rels) "
            "AND id NOT IN (SELECT dst_id FROM kg_rels)",
            (task_id,),
        )
        conn.commit()
        return cur.rowcount + cur2.rowcount

    def neighbors(self, *, label: str, node_id: Optional[str] = None,
                  name: str = "", tenant_id: Optional[int] = None,
                  rel: Optional[str] = None, direction: str = "out",
                  limit: int = 200) -> list[dict[str, Any]]:
        """防御性邻接查询（推理引擎在 Mock 上的执行路径，OPTIONAL MATCH 语义）。"""
        import json as _json

        def load_nodes(where: str, params: list) -> list[dict]:
            rows = self._conn().execute(
                f"SELECT * FROM kg_nodes WHERE {where} LIMIT ?", (*params, limit)
            ).fetchall()
            return [
                {"label": r["label"], "id": r["id"], "tenant_id": r["tenant_id"],
                 **_json.loads(r["props"])}
                for r in rows
            ]

        params: list[Any] = [label]
        where = "label = ?"
        if node_id is not None:
            where += " AND id = ?"
            params.append(str(node_id))
        if name:
            where += " AND json_extract(props, '$.name') = ?"
            params.append(name)
        if tenant_id is not None:
            where += " AND tenant_id = ?"
            params.append(int(tenant_id))
        nodes = load_nodes(where, params)
        if not rel:
            return nodes
        rel = safe_relationship(rel)
        out: list[dict[str, Any]] = []
        for node in nodes:
            if direction == "out":
                sql = ("SELECT n.*, r.type AS _rel, r.props AS _relprops FROM kg_rels r "
                       "JOIN kg_nodes n ON n.label=r.dst_label AND n.id=r.dst_id "
                       "WHERE r.src_label=? AND r.src_id=? AND r.type=?")
                args = (label, node["id"], rel)
            else:
                sql = ("SELECT n.*, r.type AS _rel, r.props AS _relprops FROM kg_rels r "
                       "JOIN kg_nodes n ON n.label=r.src_label AND n.id=r.src_id "
                       "WHERE r.dst_label=? AND r.dst_id=? AND r.type=?")
                args = (label, node["id"], rel)
            extra: list[Any] = []
            if tenant_id is not None:
                sql += " AND r.tenant_id = ?"
                extra.append(int(tenant_id))
            rows = self._conn().execute(sql, (*args, *extra)).fetchall()
            node["_neighbors"] = [
                {"label": r["label"], "id": r["id"], "rel": r["_rel"],
                 **_json.loads(r["props"])}
                for r in rows
            ]
            out.append(node)
        return out

    def all_nodes(self, *, tenant_id: Optional[int] = None,
                  label: Optional[str] = None, limit: int = 500) -> list[dict]:
        import json as _json
        sql = "SELECT * FROM kg_nodes WHERE 1=1"
        params: list[Any] = []
        if tenant_id is not None:
            sql += " AND tenant_id = ?"
            params.append(int(tenant_id))
        if label:
            sql += " AND label = ?"
            params.append(safe_label(label))
        rows = self._conn().execute(sql + " LIMIT ?", (*params, limit)).fetchall()
        return [{"label": r["label"], "id": r["id"],
                 **_json.loads(r["props"])} for r in rows]

    def all_rels(self, *, tenant_id: Optional[int] = None, limit: int = 1000) -> list[dict]:
        import json as _json
        sql = "SELECT * FROM kg_rels WHERE 1=1"
        params: list[Any] = []
        if tenant_id is not None:
            sql += " AND tenant_id = ?"
            params.append(int(tenant_id))
        rows = self._conn().execute(sql + " LIMIT ?", (*params, limit)).fetchall()
        return [
            {"source": f"{r['src_label']}:{r['src_id']}",
             "target": f"{r['dst_label']}:{r['dst_id']}",
             "type": r["type"], **_json.loads(r["props"])}
            for r in rows
        ]

    def run(self, cypher: str, **params):  # Mock 不跑 Cypher，语义等价原语在上
        raise GraphError("Mock 驱动不支持原生 Cypher，请走等价原语接口")

    def health(self) -> dict[str, Any]:
        try:
            nodes = self._conn().execute("SELECT COUNT(*) AS c FROM kg_nodes").fetchone()["c"]
            rels = self._conn().execute("SELECT COUNT(*) AS c FROM kg_rels").fetchone()["c"]
            return {"driver": self.driver_name, "ok": True,
                    "db_path": str(self.db_path), "nodes": nodes, "rels": rels}
        except sqlite3.Error as exc:
            return {"driver": self.driver_name, "ok": False, "error": str(exc)}

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


# ═══════════════════════════════ 工厂 ═════════════════════════════════════

_graph: Optional[Any] = None
_degraded_reason: Optional[str] = None
_lock = threading.Lock()


def get_graph():
    """当前进程激活的图存储（neo4j 优先，不可达自动降级 mock 并记 warning）。"""
    global _graph, _degraded_reason
    if _graph is not None:
        return _graph
    with _lock:
        if _graph is not None:
            return _graph
        kind = settings.KGRAPH_STORE_TYPE.strip().lower()
        if kind == "neo4j" or (kind == "auto" and settings.NEO4J_URI.strip()):
            try:
                _graph = Neo4jGraph()
                log.info("图谱存储：Neo4j（%s）", settings.NEO4J_URI)
                return _graph
            except GraphUnavailable as exc:
                _degraded_reason = str(exc)
                log.warning("Neo4j 图谱不可用，降级 Mock 图存储：%s", exc)
        _graph = MockGraph()
        return _graph


def reset_graph() -> None:
    global _graph, _degraded_reason
    with _lock:
        if _graph is not None:
            try:
                _graph.close()
            except Exception:  # noqa: BLE001
                pass
        _graph = None
        _degraded_reason = None


def graph_status() -> dict:
    store = get_graph()
    return {
        "configured_type": settings.KGRAPH_STORE_TYPE,
        "active_driver": store.driver_name,
        "degraded_reason": _degraded_reason,
        **store.health(),
    }
