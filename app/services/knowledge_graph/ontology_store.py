"""静态本体词表：MySQL 权威源 + 发布投影 + 概念晋升。

数据流（与 `seed_data.py` 头部的旧口径相比，权威源从代码换成了 DB）：

    MySQL 词表（可编辑、可版本化、可按租户）
        │  发布（显式动作，向量未就绪按严格模式失败）
        ▼
    Neo4j 静态层（只读投影，Label / 关系类型不变）
        ▲
        │  业务 ETL 只 MATCH + 建 RESOLVED_TO
    动态实例层

为什么还要投影到 Neo4j、而不是让推理直接查 MySQL：差距分析的证据链是一条
Cypher 同时取岗位/技能/标准/概念，`RESOLVED_TO` 也按概念 id 在图上建；换数据源
要重写读路径和全量图谱测试，收益不划算。DB 是权威源，图只是它的只读副本。

租户规则：`tenant_id = 0` 是平台级（全平台共享），非 0 是租户自定义。投影时
平台级节点 id 直接用 code，租户级用 `t{tenant_id}:{code}`，所以「两租户同 code」
不会撞 Neo4j 的 id 唯一约束。
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional, Sequence

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from app.models.kg_ontology import (
    CONCEPT_ORIGIN_PROMOTED,
    CONCEPT_ORIGIN_SEED,
    EMBEDDING_STATE_NONE,
    EMBEDDING_STATE_READY,
    EMBEDDING_STATE_STALE,
    PLATFORM_TENANT_ID,
    RELEASE_STATUS_FAILED,
    RELEASE_STATUS_PENDING,
    RELEASE_STATUS_PROJECTED,
    STANDARD_STATUS_PUBLISHED,
    STANDARD_STATUSES,
    KgConceptStandardLink,
    KgIndustryStandard,
    KgJobRole,
    KgMajorCategory,
    KgOntologyRelease,
    KgRequiredSkill,
    KgSkillConcept,
    KgSkillConceptLink,
    KgSkillRoleLink,
)
from app.services.knowledge_graph import ontology as kg_ontology
from app.services.knowledge_graph import seed_data
from app.services.knowledge_graph.schema import (
    LABEL_INDUSTRY_STANDARD,
    LABEL_JOB_ROLE,
    LABEL_REQUIRED_SKILL,
    LABEL_SKILL_CONCEPT,
    REL_ALIGNS_WITH,
    REL_MANDATES,
    REL_QUALIFIES,
    REL_REQUIRES_CONCEPT,
)
from app.services.knowledge_graph.store import GraphError

log = logging.getLogger(__name__)


class OntologyPublishError(kg_ontology.OntologyActionError):
    """发布失败：`status_code` 供接口层映射成 HTTP 状态码。"""


# ── 通用工具 ─────────────────────────────────────────────────────────────


def _model_name() -> str:
    try:
        return kg_ontology._local_model_name()
    except Exception:  # noqa: BLE001 - 发布记录里的模型名不能拖垮发布
        return ""


def _node_id(tenant_id: int, code: str) -> str:
    """词条在图里的节点 id：平台级用 code，租户级带 tenant 前缀。"""
    tenant_id = int(tenant_id or 0)
    return code if tenant_id == PLATFORM_TENANT_ID else f"t{tenant_id}:{code}"


def _scope(column, tenant_id: int):
    """「平台级 ∪ 本租户」的 SQL 条件。"""
    tenant_id = int(tenant_id or 0)
    if tenant_id == PLATFORM_TENANT_ID:
        return column == PLATFORM_TENANT_ID
    return or_(column == PLATFORM_TENANT_ID, column == tenant_id)


def _load_scope(db: Session, model, tenant_id: int) -> list[Any]:
    return list(db.scalars(select(model).where(_scope(model.tenant_id, tenant_id))))


def _upsert(db: Session, model, *, tenant_id: int,
            match: dict[str, Any], **fields):
    """按 (tenant_id, match...) 查一行：存在就更新 fields，不存在就新建。

    `match` 是唯一键字段（实体用 code，关系表用两端 code），新建时一并写入。
    """
    conditions = [model.tenant_id == int(tenant_id)]
    conditions.extend(getattr(model, key) == value for key, value in match.items())
    row = db.scalar(select(model).where(*conditions))
    if row is None:
        row = model(tenant_id=int(tenant_id), **match, **fields)
        db.add(row)
        return row, True
    for key, value in fields.items():
        setattr(row, key, value)
    return row, False


def _loads_list(value: Optional[str]) -> list[Any]:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _embedding_value(row: KgSkillConcept) -> Optional[list[float]]:
    if not row.embedding:
        return None
    try:
        parsed = json.loads(row.embedding)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, list) else None


# ── 种子导入（代码夹具 → DB，只做一次/可重复）─────────────────────────────


def import_seed(db: Session, *, tenant_id: int = PLATFORM_TENANT_ID) -> dict[str, int]:
    """把 `seed_data` 的真实权威标准导入 DB（幂等）。

    只写词表内容，不重算已有概念的向量，也不覆盖 `origin=promoted` 的概念来源。
    名称变化会把向量标成 stale，下一次发布重算。
    """
    tenant_id = int(tenant_id or PLATFORM_TENANT_ID)
    counts = {
        "standards": 0, "job_roles": 0, "skills": 0, "concepts": 0,
        "skill_role_links": 0, "concept_standard_links": 0,
        "skill_concept_links": 0, "major_categories": 0,
    }

    for major in seed_data.MAJOR_CATEGORIES:
        _upsert(
            db, KgMajorCategory, tenant_id=tenant_id,
            match={"code": major["code"]},
            name=major["name"], parent_code=major.get("parent_code", ""))
        counts["major_categories"] += 1

    for std in seed_data.STANDARDS:
        _upsert(
            db, KgIndustryStandard, tenant_id=tenant_id,
            match={"code": std["id"]},
            name=std["name"], version=std.get("version", ""),
            issuer=std.get("issuer", ""), source_url="",
            effective_date="", status=STANDARD_STATUS_PUBLISHED,
            major_categories=json.dumps(
                seed_data.STANDARD_MAJOR_CATEGORIES.get(std["id"], []),
                ensure_ascii=False))
        counts["standards"] += 1

    for role in seed_data.JOB_ROLES:
        _upsert(
            db, KgJobRole, tenant_id=tenant_id,
            match={"code": role["id"]},
            name=role["name"], level=role.get("level", "L2"),
            description=role.get("description", ""),
            major_categories=json.dumps(
                seed_data.ROLE_MAJOR_CATEGORIES.get(role["id"], []),
                ensure_ascii=False),
            market_source="", review_due_date="")
        counts["job_roles"] += 1

    for skill in seed_data.REQUIRED_SKILLS:
        _upsert(
            db, KgRequiredSkill, tenant_id=tenant_id,
            match={"code": skill["id"]},
            name=skill["name"], competency_level=skill.get("competency_level", "L2"),
            standard_code=skill.get("standard", ""))
        counts["skills"] += 1

    for concept in seed_data.SKILL_CONCEPTS:
        existing = db.scalar(
            select(KgSkillConcept)
            .where(KgSkillConcept.tenant_id == tenant_id,
                   KgSkillConcept.code == concept["id"]))
        old_name = existing.name if existing is not None else None
        row, created = _upsert(
            db, KgSkillConcept, tenant_id=tenant_id,
            match={"code": concept["id"]},
            name=concept["name"], category=concept.get("category", "通用"))
        if created:
            row.origin = CONCEPT_ORIGIN_SEED
            row.embedding_state = EMBEDDING_STATE_NONE
        else:
            # 改了概念文本：旧向量已经不能代表这条概念，发布时重算
            if old_name != concept["name"] and row.embedding:
                row.embedding_state = EMBEDDING_STATE_STALE
            if row.origin != CONCEPT_ORIGIN_PROMOTED:
                row.origin = CONCEPT_ORIGIN_SEED
        counts["concepts"] += 1

    for skill_code, role_code in seed_data.SKILL_QUALIFIES_ROLE:
        _upsert(
            db, KgSkillRoleLink, tenant_id=tenant_id,
            match={"skill_code": skill_code, "role_code": role_code})
        counts["skill_role_links"] += 1

    for concept_code, standard_code in seed_data.CONCEPT_ALIGNS_STANDARD:
        _upsert(
            db, KgConceptStandardLink, tenant_id=tenant_id,
            match={"concept_code": concept_code, "standard_code": standard_code})
        counts["concept_standard_links"] += 1

    for skill_code, concept_code in seed_data.SKILL_REQUIRES_CONCEPT:
        _upsert(
            db, KgSkillConceptLink, tenant_id=tenant_id,
            match={"skill_code": skill_code, "concept_code": concept_code})
        counts["skill_concept_links"] += 1

    db.commit()
    kg_ontology.invalidate_concept_index()
    log.info("本体词表导入完成：tenant=%s %s", tenant_id, counts)
    return counts


# ── 发布：DB → Neo4j 静态层 ──────────────────────────────────────────────


def _ensure_embeddings(
    db: Session, concepts: Sequence[KgSkillConcept], *,
    force: bool, strict: bool,
) -> dict[str, Any]:
    """补齐/重算概念向量；返回本次向量状态（ok / degraded）。"""
    pending = [
        c for c in concepts
        if force or not c.embedding or c.embedding_state != EMBEDDING_STATE_READY
    ]
    if not pending:
        return {"status": "ok", "computed": 0, "model": _model_name()}

    vectors = kg_ontology.embed_texts([c.name for c in pending])
    model = _model_name()
    if vectors is None or len(vectors) != len(pending):
        reason = ("向量服务不可用，概念向量未就绪"
                  if vectors is None else
                  f"向量数量不匹配（期望 {len(pending)}，实际 {len(vectors)}）")
        if strict:
            raise OntologyPublishError(f"{reason}，发布已中止", status_code=503)
        log.warning("本体发布降级：%s（保留已有向量，仅投影结构）", reason)
        return {"status": "degraded", "reason": reason, "computed": 0,
                "model": model}

    for row, vector in zip(pending, vectors):
        row.embedding = json.dumps(vector)
        row.embedding_state = EMBEDDING_STATE_READY
        row.embedding_model = model
    db.flush()
    return {"status": "ok", "computed": len(pending), "model": model}


def _project_standard(graph, row: KgIndustryStandard, release_id: int) -> str:
    node_id = _node_id(row.tenant_id, row.code)
    graph.run(
        f"MERGE (n:{LABEL_INDUSTRY_STANDARD} {{id: $id}}) "
        "SET n.code=$code, n.name=$name, n.version=$version, n.issuer=$issuer, "
        "n.source_url=$source_url, n.effective_date=$effective_date, "
        "n.status=$status, n.major_categories=$major_categories, "
        "n.tenant_id=$tenant, n.release_id=$rid",
        id=node_id, code=row.code, name=row.name, version=row.version,
        issuer=row.issuer, source_url=row.source_url,
        effective_date=row.effective_date, status=row.status,
        major_categories=row.major_categories, tenant=int(row.tenant_id),
        rid=release_id)
    return node_id


def _project_role(graph, row: KgJobRole, release_id: int) -> str:
    node_id = _node_id(row.tenant_id, row.code)
    graph.run(
        f"MERGE (n:{LABEL_JOB_ROLE} {{id: $id}}) "
        "SET n.code=$code, n.name=$name, n.level=$level, "
        "n.description=$description, n.major_categories=$major_categories, "
        "n.market_source=$market_source, n.review_due_date=$review_due_date, "
        "n.tenant_id=$tenant, n.release_id=$rid",
        id=node_id, code=row.code, name=row.name, level=row.level,
        description=row.description, major_categories=row.major_categories,
        market_source=row.market_source, review_due_date=row.review_due_date,
        tenant=int(row.tenant_id), rid=release_id)
    return node_id


def _project_skill(graph, row: KgRequiredSkill, release_id: int) -> str:
    node_id = _node_id(row.tenant_id, row.code)
    graph.run(
        f"MERGE (n:{LABEL_REQUIRED_SKILL} {{id: $id}}) "
        "SET n.code=$code, n.name=$name, n.competency_level=$competency_level, "
        "n.standard_code=$standard_code, n.tenant_id=$tenant, n.release_id=$rid",
        id=node_id, code=row.code, name=row.name,
        competency_level=row.competency_level, standard_code=row.standard_code,
        tenant=int(row.tenant_id), rid=release_id)
    return node_id


def _project_concept_node(graph, row: KgSkillConcept, release_id: Optional[int]) -> str:
    node_id = _node_id(row.tenant_id, row.code)
    # DB 里还没有向量（首次离线播种 / 向量服务不可用）时保留图里已有的向量，
    # 绝不把存量向量抹成 null —— 那会让所有对齐静默退化成精确匹配。
    embedding_expr = ("n.embedding=$embedding" if row.embedding
                      else "n.embedding=coalesce(n.embedding, $embedding)")
    graph.run(
        f"MERGE (n:{LABEL_SKILL_CONCEPT} {{id: $id}}) "
        "SET n.code=$code, n.name=$name, n.category=$category, "
        f"{embedding_expr}, n.embedding_state=$state, "
        "n.embedding_model=$model, n.origin=$origin, "
        "n.tenant_id=$tenant, n.release_id=$rid",
        id=node_id, code=row.code, name=row.name, category=row.category,
        embedding=_embedding_value(row), state=row.embedding_state,
        model=row.embedding_model, origin=row.origin,
        tenant=int(row.tenant_id), rid=release_id)
    return node_id


def _project_relation(graph, *, rel_type: str, source_label: str, source_id: str,
                      target_label: str, target_id: str, tenant_id: int,
                      release_id: int) -> str:
    graph.run(
        f"MATCH (a:{source_label} {{id: $source}}) "
        f"MATCH (b:{target_label} {{id: $target}}) "
        f"MERGE (a)-[r:{rel_type}]->(b) "
        "SET r.tenant_id=$tenant, r.release_id=$rid",
        source=source_id, target=target_id, tenant=int(tenant_id),
        rid=release_id)
    return f"{source_id}|{rel_type}|{target_id}"


def _lookup(mapping: dict[tuple[int, str], str], tenant_id: int,
            code: str) -> Optional[str]:
    """租户优先、平台兜底：租户词条可以指向平台词条，反之不行。"""
    return mapping.get((int(tenant_id), code)) or mapping.get(
        (PLATFORM_TENANT_ID, code))


_STATIC_NODE_LABELS = (
    LABEL_INDUSTRY_STANDARD, LABEL_JOB_ROLE,
    LABEL_REQUIRED_SKILL, LABEL_SKILL_CONCEPT,
)


def _prune_scope(graph, *, tenant_id: int, node_ids: dict[str, list[str]],
                 rel_keys: set[str]) -> dict[str, int]:
    """删除本发布范围内、已不在当前词表里的静态节点与关系。

    投影只做 MERGE，词表删行后图里会留下孤儿；这里按「本次应当存在的 id /
    关系三元组」做差集清理。租户发布只清自己的行，平台行由平台发布清理。
    """
    tenant = int(tenant_id)
    pruned_nodes = 0
    for label in _STATIC_NODE_LABELS:
        rows = graph.run(
            f"MATCH (n:{label}) "
            "WHERE (n.tenant_id = $tenant "
            "       OR ($tenant = 0 AND n.tenant_id IS NULL)) "
            "AND NOT n.id IN $ids "
            "WITH collect(n) AS stale, count(n) AS c "
            "FOREACH (x IN stale | DETACH DELETE x) "
            "RETURN c",
            tenant=tenant, ids=list(node_ids.get(label, [])))
        pruned_nodes += int(rows[0]["c"]) if rows else 0

    rows = graph.run(
        "MATCH (a)-[r:MANDATES|QUALIFIES|ALIGNS_WITH|REQUIRES_CONCEPT]->(b) "
        "WHERE (r.tenant_id = $tenant "
        "       OR ($tenant = 0 AND r.tenant_id IS NULL)) "
        "AND NOT (a.id + '|' + type(r) + '|' + b.id) IN $keys "
        "WITH collect(r) AS stale, count(r) AS c "
        "FOREACH (x IN stale | DELETE x) "
        "RETURN c",
        tenant=tenant, keys=sorted(rel_keys))
    pruned_rels = int(rows[0]["c"]) if rows else 0
    return {"nodes": pruned_nodes, "relations": pruned_rels}


def _project_graph(db: Session, *, tenant_id: int, release_id: int
                   ) -> tuple[dict, dict, dict]:
    graph = kg_ontology.get_graph()
    standards = _load_scope(db, KgIndustryStandard, tenant_id)
    roles = _load_scope(db, KgJobRole, tenant_id)
    skills = _load_scope(db, KgRequiredSkill, tenant_id)
    concepts = _load_scope(db, KgSkillConcept, tenant_id)
    majors = _load_scope(db, KgMajorCategory, tenant_id)
    skill_roles = _load_scope(db, KgSkillRoleLink, tenant_id)
    concept_standards = _load_scope(db, KgConceptStandardLink, tenant_id)
    skill_concepts = _load_scope(db, KgSkillConceptLink, tenant_id)

    std_ids: dict[tuple[int, str], str] = {}
    role_ids: dict[tuple[int, str], str] = {}
    skill_ids: dict[tuple[int, str], str] = {}
    concept_ids: dict[tuple[int, str], str] = {}

    for row in majors:
        # 专业大类目前只进 DB（前端覆盖度看板用），不发明图 Schema 里的新 Label
        _node_id(row.tenant_id, row.code)

    for row in standards:
        std_ids[(int(row.tenant_id), row.code)] = _project_standard(
            graph, row, release_id)
    for row in roles:
        role_ids[(int(row.tenant_id), row.code)] = _project_role(
            graph, row, release_id)
    for row in skills:
        skill_ids[(int(row.tenant_id), row.code)] = _project_skill(
            graph, row, release_id)
    for row in concepts:
        concept_ids[(int(row.tenant_id), row.code)] = _project_concept_node(
            graph, row, release_id)

    rel_counts = {"mandates": 0, "qualifies": 0, "aligns_with": 0,
                  "requires_concept": 0}
    rel_keys: set[str] = set()

    for row in skills:
        if not row.standard_code:
            continue
        source = skill_ids.get((int(row.tenant_id), row.code))
        target = _lookup(std_ids, row.tenant_id, row.standard_code)
        if source and target:
            rel_keys.add(_project_relation(
                graph, rel_type=REL_MANDATES,
                source_label=LABEL_INDUSTRY_STANDARD, source_id=target,
                target_label=LABEL_REQUIRED_SKILL, target_id=source,
                tenant_id=row.tenant_id, release_id=release_id))
            rel_counts["mandates"] += 1

    for row in skill_roles:
        source = _lookup(skill_ids, row.tenant_id, row.skill_code)
        target = _lookup(role_ids, row.tenant_id, row.role_code)
        if source and target:
            rel_keys.add(_project_relation(
                graph, rel_type=REL_QUALIFIES,
                source_label=LABEL_REQUIRED_SKILL, source_id=source,
                target_label=LABEL_JOB_ROLE, target_id=target,
                tenant_id=row.tenant_id, release_id=release_id))
            rel_counts["qualifies"] += 1

    for row in concept_standards:
        source = _lookup(concept_ids, row.tenant_id, row.concept_code)
        target = _lookup(std_ids, row.tenant_id, row.standard_code)
        if source and target:
            rel_keys.add(_project_relation(
                graph, rel_type=REL_ALIGNS_WITH,
                source_label=LABEL_SKILL_CONCEPT, source_id=source,
                target_label=LABEL_INDUSTRY_STANDARD, target_id=target,
                tenant_id=row.tenant_id, release_id=release_id))
            rel_counts["aligns_with"] += 1

    for row in skill_concepts:
        source = _lookup(skill_ids, row.tenant_id, row.skill_code)
        target = _lookup(concept_ids, row.tenant_id, row.concept_code)
        if source and target:
            rel_keys.add(_project_relation(
                graph, rel_type=REL_REQUIRES_CONCEPT,
                source_label=LABEL_REQUIRED_SKILL, source_id=source,
                target_label=LABEL_SKILL_CONCEPT, target_id=target,
                tenant_id=row.tenant_id, release_id=release_id))
            rel_counts["requires_concept"] += 1

    node_counts = {
        "standards": len(standards),
        "job_roles": len(roles),
        "skills": len(skills),
        "concepts": len(concepts),
    }
    node_counts["total"] = sum(node_counts.values())
    rel_counts["total"] = sum(rel_counts.values())

    pruned = _prune_scope(
        graph, tenant_id=tenant_id,
        node_ids={
            LABEL_INDUSTRY_STANDARD: list(std_ids.values()),
            LABEL_JOB_ROLE: list(role_ids.values()),
            LABEL_REQUIRED_SKILL: list(skill_ids.values()),
            LABEL_SKILL_CONCEPT: list(concept_ids.values()),
        },
        rel_keys=rel_keys)
    return node_counts, rel_counts, pruned


#: 快照版本。算法变化时递增；旧版本快照会被当作「无法精确比对」而不是误报。
_SNAPSHOT_VERSION = 2

#: 每类词条参与比对的字段。必须覆盖所有会投影到图/影响读取口径的列，
#: `release_id` 是发布溯源、`embedding` 是向量内容，都不进词表快照。
_SNAPSHOT_SPECS: dict[type, tuple[str, tuple[str, ...], tuple[str, ...]]] = {
    KgIndustryStandard: (
        "standards", ("code",),
        ("name", "version", "issuer", "source_url", "effective_date",
         "status", "major_categories")),
    KgJobRole: (
        "job_roles", ("code",),
        ("name", "level", "description", "major_categories",
         "market_source", "review_due_date")),
    KgRequiredSkill: (
        "skills", ("code",),
        ("name", "competency_level", "standard_code")),
    KgSkillConcept: (
        "concepts", ("code",),
        ("name", "category", "origin", "embedding_state", "embedding_model")),
    KgMajorCategory: (
        "major_categories", ("code",),
        ("name", "parent_code")),
    KgSkillRoleLink: (
        "skill_role_links", ("skill_code", "role_code"),
        ("skill_code", "role_code")),
    KgConceptStandardLink: (
        "concept_standard_links", ("concept_code", "standard_code"),
        ("concept_code", "standard_code")),
    KgSkillConceptLink: (
        "skill_concept_links", ("skill_code", "concept_code"),
        ("skill_code", "concept_code")),
}


def _snapshot_row(row: Any) -> dict[str, Any]:
    spec = _SNAPSHOT_SPECS.get(type(row))
    if spec is None:
        raise ValueError(f"未知的词表行类型：{type(row).__name__}")
    kind, key_fields, value_fields = spec
    key = "->".join(str(getattr(row, field)) for field in key_fields)
    values: dict[str, Any] = {}
    for field in value_fields:
        value = getattr(row, field)
        if field == "major_categories":
            # JSON 数组顺序不参与语义，排序后再比对，避免「只是换了个顺序」也报变更
            value = sorted(str(item) for item in _loads_list(value))
        values[field] = value
    return {
        "kind": kind,
        "table": row.__tablename__,
        "tenant_id": int(row.tenant_id),
        "key": key,
        "values": values,
    }


def _snapshot_for_rows(tenant_id: int, rows: Sequence[Any]) -> dict[str, Any]:
    """把一组词表行变成稳定排序的快照（发布记录与状态比对共用）。"""
    items = [_snapshot_row(row) for row in rows]
    items.sort(key=lambda item: (item["table"], item["tenant_id"], item["key"]))
    return {"version": _SNAPSHOT_VERSION, "tenant_id": int(tenant_id),
            "rows": items}


def _snapshot_for_scope(db: Session, tenant_id: int) -> dict[str, Any]:
    tenant = int(tenant_id or PLATFORM_TENANT_ID)
    rows: list[Any] = []
    for model in (KgIndustryStandard, KgJobRole, KgRequiredSkill,
                  KgSkillConcept, KgMajorCategory, KgSkillRoleLink,
                  KgConceptStandardLink, KgSkillConceptLink):
        rows.extend(_load_scope(db, model, tenant))
    return _snapshot_for_rows(tenant, rows)


def _filter_snapshot(snapshot: dict[str, Any], tenant_id: int) -> dict[str, Any]:
    tenant = int(tenant_id)
    return {
        "version": snapshot.get("version", _SNAPSHOT_VERSION),
        "tenant_id": tenant,
        "rows": [row for row in snapshot.get("rows", [])
                 if int(row.get("tenant_id", 0)) == tenant],
    }


def _fingerprint(snapshot: dict[str, Any]) -> str:
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    return "v2:" + hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _snapshot_from_release(release: Optional[KgOntologyRelease]
                           ) -> Optional[dict[str, Any]]:
    if release is None or not release.snapshot:
        return None
    try:
        parsed = json.loads(release.snapshot)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or parsed.get("version") != _SNAPSHOT_VERSION:
        return None
    return parsed


def _row_index(snapshot: dict[str, Any]) -> dict[tuple[str, int, str], dict]:
    return {
        (row["table"], int(row["tenant_id"]), row["key"]): row
        for row in snapshot.get("rows", [])
    }


def _diff_snapshots(current: dict[str, Any], previous: dict[str, Any]
                    ) -> dict[str, Any]:
    """按稳定键做差集；只有 values 变化才算 updated。"""
    now = _row_index(current)
    before = _row_index(previous)

    def _item(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "kind": row.get("kind", ""),
            "table": row.get("table", ""),
            "tenant_id": int(row.get("tenant_id", 0)),
            "key": row.get("key", ""),
            "name": (row.get("values") or {}).get("name", ""),
        }

    added = [now[key] for key in now.keys() - before.keys()]
    removed = [before[key] for key in before.keys() - now.keys()]
    updated = [now[key] for key in now.keys() & before.keys()
               if now[key].get("values") != before[key].get("values")]

    def _bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
        rows = sorted(rows, key=lambda item: (
            item.get("table", ""), item.get("tenant_id", 0), item.get("key", "")))
        return {"total": len(rows), "items": [_item(row) for row in rows]}

    return {"added": _bucket(added), "updated": _bucket(updated),
            "removed": _bucket(removed)}


def _empty_diff() -> dict[str, Any]:
    return {"added": {"total": 0, "items": []},
            "updated": {"total": 0, "items": []},
            "removed": {"total": 0, "items": []}}


def _merge_diffs(*diffs: dict[str, Any]) -> dict[str, Any]:
    merged = _empty_diff()
    for diff in diffs:
        for action in ("added", "updated", "removed"):
            merged[action]["items"].extend(diff[action]["items"])
            merged[action]["total"] += diff[action]["total"]
    return merged


def _snapshot_counts(snapshot: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {
        "standards": 0, "job_roles": 0, "skills": 0, "concepts": 0,
        "major_categories": 0, "skill_role_links": 0,
        "concept_standard_links": 0, "skill_concept_links": 0,
    }
    for row in snapshot.get("rows", []):
        kind = row.get("kind", "")
        if kind in counts:
            counts[kind] += 1
    counts["total"] = sum(counts.values())
    return counts


def _latest_projected(db: Session, tenant_id: int) -> Optional[KgOntologyRelease]:
    """某范围**自己**最近一次成功发布（不并平台，避免拿平台发布误当租户发布）。"""
    return db.scalar(
        select(KgOntologyRelease)
        .where(KgOntologyRelease.tenant_id == int(tenant_id))
        .where(KgOntologyRelease.status == RELEASE_STATUS_PROJECTED)
        .order_by(KgOntologyRelease.id.desc())
        .limit(1))


def _status_piece(db: Session, current: dict[str, Any], tenant_id: int
                  ) -> dict[str, Any]:
    """单范围（平台 0 / 某租户）的「是否落后于自己最近一次发布」。"""
    tenant = int(tenant_id)
    piece = _filter_snapshot(current, tenant)
    release = _latest_projected(db, tenant)
    previous = _snapshot_from_release(release)
    if release is None:
        return {"tenant_id": tenant, "dirty": bool(piece["rows"]),
                "diff_available": True, "release": None,
                "changes": _diff_snapshots(piece, _empty_snapshot(tenant))}
    if previous is not None:
        diff = _diff_snapshots(piece, _filter_snapshot(previous, tenant))
        dirty = any(diff[action]["total"] for action in
                    ("added", "updated", "removed"))
        return {"tenant_id": tenant, "dirty": dirty,
                "diff_available": True, "release": _release_dict(release),
                "changes": diff}
    # 历史发布没有快照：只能按指纹判断，明细不可得
    dirty = (not release.fingerprint
             or release.fingerprint != _fingerprint(piece))
    return {"tenant_id": tenant, "dirty": dirty,
            "diff_available": False, "release": _release_dict(release),
            "changes": None}


def _empty_snapshot(tenant_id: int) -> dict[str, Any]:
    return {"version": _SNAPSHOT_VERSION, "tenant_id": int(tenant_id),
            "rows": []}


def ontology_status(db: Session, *, tenant_id: int) -> dict[str, Any]:
    """精确回答「当前词表是否落后于最近一次发布」，并给出增删改明细。

    租户视角拆成两段比对：平台词条对齐平台发布，租户词条对齐租户发布。
    这样平台刚发布过、租户没变时，不会误报租户「有待发布修改」。
    """
    tenant = int(tenant_id or PLATFORM_TENANT_ID)
    current = _snapshot_for_scope(db, tenant)
    platform = _status_piece(db, current, PLATFORM_TENANT_ID)
    pieces = [platform]
    if tenant != PLATFORM_TENANT_ID:
        pieces.append(_status_piece(db, current, tenant))

    available = [piece["changes"] for piece in pieces
                 if piece["diff_available"] and piece["changes"] is not None]
    diff_available = all(piece["diff_available"] for piece in pieces)
    changes = _merge_diffs(*available) if available else None
    return {
        "tenant_id": tenant,
        "dirty": any(piece["dirty"] for piece in pieces),
        "diff_available": diff_available,
        "current_fingerprint": _fingerprint(current),
        "counts": _snapshot_counts(current),
        "changes": changes,
        "release": (pieces[1]["release"] if len(pieces) > 1
                    else platform["release"]),
        "platform_release": platform["release"] if len(pieces) > 1 else None,
        "tenant_release": pieces[1]["release"] if len(pieces) > 1 else None,
        "pieces": [
            {"tenant_id": piece["tenant_id"], "dirty": piece["dirty"],
             "diff_available": piece["diff_available"]}
            for piece in pieces
        ],
    }


def _release_dict(release: KgOntologyRelease) -> dict[str, Any]:
    return {
        "release_id": release.id,
        "tenant_id": release.tenant_id,
        "status": release.status,
        "node_counts": _loads_dict(release.node_counts),
        "rel_counts": _loads_dict(release.rel_counts),
        "vector_model": release.vector_model,
        "fingerprint": release.fingerprint,
        "has_snapshot": bool(release.snapshot)
        and release.fingerprint.startswith("v2:"),
        "operator_id": release.operator_id,
        "error": release.error,
        "created_at": release.created_at.isoformat() if release.created_at else None,
    }


def _loads_dict(value: Optional[str]) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def publish(db: Session, *, tenant_id: int = PLATFORM_TENANT_ID,
            operator_id: Optional[int] = None, force: bool = False,
            strict_vectors: bool = True) -> dict[str, Any]:
    """把 DB 词表投影到 Neo4j 静态层，并写一条发布记录。

    `strict_vectors=True` 时，只要概念向量需要重算而向量服务不可用就直接失败
    （发布出去的对齐锚点没有向量等于坏数据）；`strict_vectors=False` 仅供首次
    播种 / 离线部署，允许「结构先上、向量后补」，任务结果与健康检查会看到降级。

    幂等：节点 MERGE、关系 MERGE；重复发布只更新属性与 release_id。
    """
    tenant_id = int(tenant_id or PLATFORM_TENANT_ID)
    release = KgOntologyRelease(
        tenant_id=tenant_id, status=RELEASE_STATUS_PENDING,
        node_counts="{}", rel_counts="{}", vector_model=_model_name(),
        operator_id=operator_id, error="")
    db.add(release)
    db.commit()
    db.refresh(release)

    try:
        concepts = _load_scope(db, KgSkillConcept, tenant_id)
        vector_state = _ensure_embeddings(
            db, concepts, force=force, strict=strict_vectors)
        node_counts, rel_counts, pruned = _project_graph(
            db, tenant_id=tenant_id, release_id=release.id)

        rows = (
            _load_scope(db, KgIndustryStandard, tenant_id)
            + _load_scope(db, KgJobRole, tenant_id)
            + _load_scope(db, KgRequiredSkill, tenant_id)
            + concepts
            + _load_scope(db, KgMajorCategory, tenant_id)
            + _load_scope(db, KgSkillRoleLink, tenant_id)
            + _load_scope(db, KgConceptStandardLink, tenant_id)
            + _load_scope(db, KgSkillConceptLink, tenant_id)
        )
        snapshot = _snapshot_for_rows(tenant_id, rows)
        release.status = RELEASE_STATUS_PROJECTED
        release.node_counts = json.dumps(node_counts, ensure_ascii=False)
        release.rel_counts = json.dumps(rel_counts, ensure_ascii=False)
        release.fingerprint = _fingerprint(snapshot)
        release.snapshot = json.dumps(snapshot, ensure_ascii=False,
                                      sort_keys=True, separators=(",", ":"))
        release.vector_model = vector_state.get("model") or release.vector_model
        release.error = ""
        for row in rows:
            # 平台行被每次租户发布重投影，但 release_id 只记「本租户自己的发布」，
            # 避免 A 租户发一次就把 B 租户/平台行的发布溯源改掉。
            if int(row.tenant_id) == tenant_id:
                row.release_id = release.id
        db.commit()
        db.refresh(release)
        kg_ontology.invalidate_concept_index()
        payload = _release_dict(release)
        payload["vector_status"] = vector_state.get("status", "ok")
        payload["warning"] = vector_state.get("reason", "")
        payload["pruned"] = pruned
        log.info("本体发布完成：tenant=%s release=%s nodes=%s rels=%s pruned=%s",
                 tenant_id, release.id, node_counts, rel_counts, pruned)
        return payload
    except OntologyPublishError as exc:
        db.rollback()
        release.status = RELEASE_STATUS_FAILED
        release.error = str(exc)[:2000]
        db.commit()
        raise
    except GraphError as exc:
        db.rollback()
        release.status = RELEASE_STATUS_FAILED
        release.error = f"图库写入失败：{exc}"[:2000]
        db.commit()
        raise OntologyPublishError(
            f"图库写入失败，发布未完成：{exc}", status_code=503) from exc
    except Exception as exc:  # noqa: BLE001 - 发布必须留下失败记录
        db.rollback()
        release.status = RELEASE_STATUS_FAILED
        release.error = f"{type(exc).__name__}: {exc}"[:2000]
        db.commit()
        raise


# ── 单条概念晋升（复核用）────────────────────────────────────────────────


def _project_single_concept(graph, row: KgSkillConcept) -> None:
    _project_concept_node(graph, row, release_id=None)


def promote_concept(
    db: Session, *, name: str, category: str = "通用",
    standard_id: Optional[str] = None, tenant_id: int = PLATFORM_TENANT_ID,
    operator_id: Optional[int] = None,
) -> dict[str, Any]:
    """把复核条目晋升成平台级概念（同名复用），同步写 DB 与图。

    - 概念是全平台共享的，所以落 `tenant_id=0`；
    - 向量服务不可用时直接 503，绝不落一个没有 embedding 的概念；
    - 若指定标准，关系按标准的租户归属建（平台标准 -> 0，租户标准 -> 该租户），
      这样「平台概念对齐租户标准」不会被别的租户看到。
    """
    name = (name or "").strip()
    if not name:
        raise kg_ontology.OntologyActionError("概念名称不能为空")

    standard: Optional[KgIndustryStandard] = None
    if standard_id:
        standard = db.scalar(
            select(KgIndustryStandard)
            .where(KgIndustryStandard.code == standard_id)
            .where(_scope(KgIndustryStandard.tenant_id, tenant_id))
            .order_by(KgIndustryStandard.tenant_id.desc())
            .limit(1))
        if standard is None:
            raise kg_ontology.OntologyActionError("目标标准不存在", status_code=404)

    existing = db.scalar(
        select(KgSkillConcept)
        .where(KgSkillConcept.tenant_id == PLATFORM_TENANT_ID)
        .where(KgSkillConcept.name == name)
        .limit(1))
    created = existing is None
    if existing is not None:
        concept = existing
        if not concept.embedding or concept.embedding_state != EMBEDDING_STATE_READY:
            vectors = kg_ontology.embed_texts([name])
            if vectors is None:
                raise kg_ontology.OntologyActionError(
                    "向量服务不可用，无法为已有概念补齐向量", status_code=503)
            concept.embedding = json.dumps(vectors[0])
            concept.embedding_state = EMBEDDING_STATE_READY
            concept.embedding_model = _model_name()
    else:
        vectors = kg_ontology.embed_texts([name])
        if vectors is None:
            raise kg_ontology.OntologyActionError(
                "向量服务不可用，暂不能晋升新概念（否则无法参与后续对齐）",
                status_code=503)
        code = "concept-promoted-" + hashlib.sha1(
            name.encode("utf-8")).hexdigest()[:12]
        concept = KgSkillConcept(
            tenant_id=PLATFORM_TENANT_ID, code=code, name=name,
            category=category or "通用", origin=CONCEPT_ORIGIN_PROMOTED,
            embedding_state=EMBEDDING_STATE_READY,
            embedding=json.dumps(vectors[0]), embedding_model=_model_name())
        db.add(concept)

    if standard is not None:
        link = db.scalar(
            select(KgConceptStandardLink)
            .where(KgConceptStandardLink.concept_code == concept.code)
            .where(KgConceptStandardLink.standard_code == standard.code)
            .where(KgConceptStandardLink.tenant_id == standard.tenant_id)
            .limit(1))
        if link is None:
            db.add(KgConceptStandardLink(
                tenant_id=int(standard.tenant_id),
                concept_code=concept.code, standard_code=standard.code))

    db.flush()
    try:
        graph = kg_ontology.get_graph()
        _project_single_concept(graph, concept)
        if standard is not None:
            _project_relation(
                graph, rel_type=REL_ALIGNS_WITH,
                source_label=LABEL_SKILL_CONCEPT,
                source_id=_node_id(concept.tenant_id, concept.code),
                target_label=LABEL_INDUSTRY_STANDARD,
                target_id=_node_id(standard.tenant_id, standard.code),
                tenant_id=standard.tenant_id, release_id=0)
        db.commit()
    except GraphError as exc:
        db.rollback()
        raise kg_ontology.OntologyActionError(
            f"图库写入失败：{exc}", status_code=503) from exc
    except Exception:
        db.rollback()
        raise

    db.refresh(concept)
    kg_ontology.invalidate_concept_index()
    return {
        "concept_id": concept.code,
        "concept_name": concept.name,
        "created": created,
        "tenant_id": concept.tenant_id,
    }


# ── 租户词表 CRUD（平台词条仍由 seed/import 管理）─────────────────────────


_ENTITY_KINDS: dict[str, dict[str, Any]] = {
    "standards": {
        "model": KgIndustryStandard,
        "fields": ("name", "version", "issuer", "source_url",
                   "effective_date", "status", "major_categories"),
        "json_list": ("major_categories",),
        "label": "标准",
    },
    "job-roles": {
        "model": KgJobRole,
        "fields": ("name", "level", "description", "major_categories",
                   "market_source", "review_due_date"),
        "json_list": ("major_categories",),
        "label": "岗位",
    },
    "skills": {
        "model": KgRequiredSkill,
        "fields": ("name", "competency_level", "standard_code"),
        "json_list": (),
        "label": "技能",
    },
    "concepts": {
        "model": KgSkillConcept,
        "fields": ("name", "category"),
        "json_list": (),
        "label": "概念",
    },
    "major-categories": {
        "model": KgMajorCategory,
        "fields": ("name", "parent_code"),
        "json_list": (),
        "label": "专业大类",
    },
}

_LINK_KINDS: dict[str, dict[str, Any]] = {
    "skill-role": {
        "model": KgSkillRoleLink,
        "left": ("skill_code", KgRequiredSkill, "技能"),
        "right": ("role_code", KgJobRole, "岗位"),
    },
    "concept-standard": {
        "model": KgConceptStandardLink,
        "left": ("concept_code", KgSkillConcept, "概念"),
        "right": ("standard_code", KgIndustryStandard, "标准"),
    },
    "skill-concept": {
        "model": KgSkillConceptLink,
        "left": ("skill_code", KgRequiredSkill, "技能"),
        "right": ("concept_code", KgSkillConcept, "概念"),
    },
}

_LEVELS = ("L1", "L2", "L3")


def _entity_spec(kind: str) -> dict[str, Any]:
    spec = _ENTITY_KINDS.get(kind)
    if spec is None:
        raise kg_ontology.OntologyActionError(
            f"不支持的词表类型：{kind}", status_code=404)
    return spec


def _owned_entity(db: Session, model, tenant_id: int, code: str):
    """只取**本租户自己的**行：平台级（tenant_id=0）词条租户不可改。"""
    return db.scalar(
        select(model)
        .where(model.tenant_id == int(tenant_id))
        .where(model.code == code)
        .limit(1))


def _visible_entity(db: Session, model, tenant_id: int, code: str):
    """引用校验：平台级 ∪ 本租户可见即可，租户行优先。"""
    return db.scalar(
        select(model)
        .where(model.code == code)
        .where(_scope(model.tenant_id, tenant_id))
        .order_by(model.tenant_id.desc())
        .limit(1))


def _clean_text(data: dict[str, Any], field: str) -> str:
    value = data.get(field)
    return value.strip() if isinstance(value, str) else ""


def _entry_values(spec: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    allowed = {"code", *spec["fields"]}
    unknown = set(data) - allowed
    if unknown:
        raise kg_ontology.OntologyActionError(
            f"不支持的字段：{', '.join(sorted(unknown))}")
    values: dict[str, Any] = {}
    for field in spec["fields"]:
        if field not in data:
            continue
        value = data[field]
        if field in spec["json_list"]:
            if not isinstance(value, list) or not all(
                    isinstance(item, str) for item in value):
                raise kg_ontology.OntologyActionError(
                    f"{field} 必须是字符串数组")
            value = json.dumps(
                [item.strip() for item in value if item.strip()],
                ensure_ascii=False)
        elif isinstance(value, str):
            value = value.strip()
        values[field] = value

    if "status" in values and values["status"] not in STANDARD_STATUSES:
        raise kg_ontology.OntologyActionError("标准状态只能是 draft / published / deprecated")
    for field in ("level", "competency_level"):
        if field in values and values[field] not in _LEVELS:
            raise kg_ontology.OntologyActionError(
                f"{field} 只能是 L1 / L2 / L3")
    return values


def _validate_skill_standard(db: Session, *, tenant_id: int,
                             values: dict[str, Any]) -> None:
    standard_code = values.get("standard_code")
    if standard_code and _visible_entity(
            db, KgIndustryStandard, tenant_id, standard_code) is None:
        raise kg_ontology.OntologyActionError(
            f"所属标准不存在或不可见：{standard_code}")


def _entry_dict(kind: str, row) -> dict[str, Any]:
    spec = _ENTITY_KINDS[kind]
    out: dict[str, Any] = {
        "kind": kind, "code": row.code, "tenant_id": row.tenant_id}
    for field in spec["fields"]:
        value = getattr(row, field)
        out[field] = _loads_list(value) if field in spec["json_list"] else value
    if kind == "concepts":
        out["origin"] = row.origin
        out["embedding_state"] = row.embedding_state
    return out


def create_entry(db: Session, *, kind: str, tenant_id: int,
                 data: dict[str, Any]) -> dict[str, Any]:
    """新增一条租户词条（tenant_id 固定为调用方租户）。

    只写 DB；图库静态层要等 `publish` 才更新。平台词条（tenant_id=0）不走这里。
    """
    spec = _entity_spec(kind)
    code = _clean_text(data, "code")
    if not code:
        raise kg_ontology.OntologyActionError("code 不能为空")
    if _owned_entity(db, spec["model"], tenant_id, code) is not None:
        raise kg_ontology.OntologyActionError(
            f"{spec['label']}已存在：{code}", status_code=409)
    values = _entry_values(spec, data)
    if not values.get("name"):
        raise kg_ontology.OntologyActionError("name 不能为空")
    if kind == "skills":
        _validate_skill_standard(db, tenant_id=tenant_id, values=values)

    row = spec["model"](tenant_id=int(tenant_id), code=code, **values)
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"item": _entry_dict(kind, row), "needs_publish": True}


def update_entry(db: Session, *, kind: str, tenant_id: int, code: str,
                 data: dict[str, Any]) -> dict[str, Any]:
    """更新本租户自己的词条；`code` 与 `tenant_id` 不可改。"""
    spec = _entity_spec(kind)
    row = _owned_entity(db, spec["model"], tenant_id, code)
    if row is None:
        raise kg_ontology.OntologyActionError(
            f"{spec['label']}不存在或不属于本租户：{code}", status_code=404)
    values = _entry_values(spec, data)
    if "name" in values and not values["name"]:
        raise kg_ontology.OntologyActionError("name 不能为空")
    if kind == "skills":
        _validate_skill_standard(db, tenant_id=tenant_id, values=values)

    old_name = row.name
    for field, value in values.items():
        setattr(row, field, value)
    if kind == "concepts" and row.name != old_name and row.embedding:
        # 概念文本已变，旧向量不再代表这条概念；发布时重算
        row.embedding_state = EMBEDDING_STATE_STALE
    db.commit()
    db.refresh(row)
    return {"item": _entry_dict(kind, row), "needs_publish": True}


def delete_entry(db: Session, *, kind: str, tenant_id: int,
                 code: str) -> dict[str, Any]:
    """删除本租户自己的词条，并清理同租户下指向它的关系行。

    平台词条不可删（查询只按本租户收口）。图库里的节点/关系由下一次发布按
    差集 prune 掉。
    """
    spec = _entity_spec(kind)
    row = _owned_entity(db, spec["model"], tenant_id, code)
    if row is None:
        raise kg_ontology.OntologyActionError(
            f"{spec['label']}不存在或不属于本租户：{code}", status_code=404)

    tenant = int(tenant_id)
    if kind == "standards":
        db.execute(
            delete(KgConceptStandardLink)
            .where(KgConceptStandardLink.tenant_id == tenant)
            .where(KgConceptStandardLink.standard_code == code))
        # 技能不再指向一个已删除的标准，避免留下悬空逻辑外键
        db.execute(
            update(KgRequiredSkill)
            .where(KgRequiredSkill.tenant_id == tenant)
            .where(KgRequiredSkill.standard_code == code)
            .values(standard_code=""))
    elif kind == "job-roles":
        db.execute(
            delete(KgSkillRoleLink)
            .where(KgSkillRoleLink.tenant_id == tenant)
            .where(KgSkillRoleLink.role_code == code))
    elif kind == "skills":
        db.execute(
            delete(KgSkillRoleLink)
            .where(KgSkillRoleLink.tenant_id == tenant)
            .where(KgSkillRoleLink.skill_code == code))
        db.execute(
            delete(KgSkillConceptLink)
            .where(KgSkillConceptLink.tenant_id == tenant)
            .where(KgSkillConceptLink.skill_code == code))
    elif kind == "concepts":
        db.execute(
            delete(KgConceptStandardLink)
            .where(KgConceptStandardLink.tenant_id == tenant)
            .where(KgConceptStandardLink.concept_code == code))
        db.execute(
            delete(KgSkillConceptLink)
            .where(KgSkillConceptLink.tenant_id == tenant)
            .where(KgSkillConceptLink.concept_code == code))

    db.delete(row)
    db.commit()
    return {"kind": kind, "code": code, "deleted": True,
            "needs_publish": True}


def _link_spec(kind: str) -> dict[str, Any]:
    spec = _LINK_KINDS.get(kind)
    if spec is None:
        raise kg_ontology.OntologyActionError(
            f"不支持的关系类型：{kind}", status_code=404)
    return spec


def create_link(db: Session, *, kind: str, tenant_id: int,
                left: str, right: str) -> dict[str, Any]:
    """新增一条租户关系行；两端都必须在「平台 ∪ 本租户」可见范围内。"""
    spec = _link_spec(kind)
    left = (left or "").strip()
    right = (right or "").strip()
    if not left or not right:
        raise kg_ontology.OntologyActionError("关系两端都不能为空")
    left_field, left_model, left_label = spec["left"]
    right_field, right_model, right_label = spec["right"]
    if _visible_entity(db, left_model, tenant_id, left) is None:
        raise kg_ontology.OntologyActionError(
            f"{left_label}不存在或不可见：{left}", status_code=404)
    if _visible_entity(db, right_model, tenant_id, right) is None:
        raise kg_ontology.OntologyActionError(
            f"{right_label}不存在或不可见：{right}", status_code=404)

    model = spec["model"]
    existing = db.scalar(
        select(model)
        .where(model.tenant_id == int(tenant_id))
        .where(getattr(model, left_field) == left)
        .where(getattr(model, right_field) == right)
        .limit(1))
    if existing is not None:
        raise kg_ontology.OntologyActionError(
            f"关系已存在：{left} -> {right}", status_code=409)

    db.add(model(tenant_id=int(tenant_id),
                 **{left_field: left, right_field: right}))
    db.commit()
    return {"kind": kind, "left": left, "right": right,
            "tenant_id": int(tenant_id), "needs_publish": True}


def delete_link(db: Session, *, kind: str, tenant_id: int,
                left: str, right: str) -> dict[str, Any]:
    spec = _link_spec(kind)
    left_field, _left_model, _left_label = spec["left"]
    right_field, _right_model, _right_label = spec["right"]
    model = spec["model"]
    row = db.scalar(
        select(model)
        .where(model.tenant_id == int(tenant_id))
        .where(getattr(model, left_field) == left)
        .where(getattr(model, right_field) == right)
        .limit(1))
    if row is None:
        raise kg_ontology.OntologyActionError(
            f"关系不存在或不属于本租户：{left} -> {right}", status_code=404)
    db.delete(row)
    db.commit()
    return {"kind": kind, "left": left, "right": right,
            "deleted": True, "needs_publish": True}


# ── 浏览 / 发布历史 ──────────────────────────────────────────────────────


def browse(db: Session, *, tenant_id: int) -> dict[str, Any]:
    """当前租户可见的词表（平台级 + 本租户），供 `GET /kgraph/ontology`。"""
    tenant_id = int(tenant_id or PLATFORM_TENANT_ID)
    standards = _load_scope(db, KgIndustryStandard, tenant_id)
    roles = _load_scope(db, KgJobRole, tenant_id)
    skills = _load_scope(db, KgRequiredSkill, tenant_id)
    concepts = _load_scope(db, KgSkillConcept, tenant_id)
    majors = _load_scope(db, KgMajorCategory, tenant_id)
    skill_roles = _load_scope(db, KgSkillRoleLink, tenant_id)
    concept_standards = _load_scope(db, KgConceptStandardLink, tenant_id)
    skill_concepts = _load_scope(db, KgSkillConceptLink, tenant_id)
    release = db.scalar(
        select(KgOntologyRelease)
        .where(_scope(KgOntologyRelease.tenant_id, tenant_id))
        .where(KgOntologyRelease.status == RELEASE_STATUS_PROJECTED)
        .order_by(KgOntologyRelease.id.desc())
        .limit(1))
    return {
        "standards": [
            {"id": r.code, "code": r.code, "name": r.name,
             "version": r.version, "issuer": r.issuer,
             "source_url": r.source_url, "effective_date": r.effective_date,
             "status": r.status, "tenant_id": r.tenant_id,
             "major_categories": _loads_list(r.major_categories)}
            for r in standards
        ],
        "job_roles": [
            {"id": r.code, "code": r.code, "name": r.name, "level": r.level,
             "description": r.description, "tenant_id": r.tenant_id,
             "major_categories": _loads_list(r.major_categories),
             "market_source": r.market_source,
             "review_due_date": r.review_due_date}
            for r in roles
        ],
        "required_skills": [
            {"id": r.code, "code": r.code, "name": r.name,
             "competency_level": r.competency_level,
             "standard": r.standard_code, "tenant_id": r.tenant_id}
            for r in skills
        ],
        "concepts": [
            {"id": r.code, "code": r.code, "name": r.name,
             "category": r.category, "tenant_id": r.tenant_id,
             "origin": r.origin, "embedding_state": r.embedding_state}
            for r in concepts
        ],
        "major_categories": [
            {"code": r.code, "name": r.name, "parent_code": r.parent_code,
             "tenant_id": r.tenant_id}
            for r in majors
        ],
        "skill_role_links": [
            {"skill_code": r.skill_code, "role_code": r.role_code,
             "tenant_id": r.tenant_id}
            for r in skill_roles
        ],
        "concept_standard_links": [
            {"concept_code": r.concept_code, "standard_code": r.standard_code,
             "tenant_id": r.tenant_id}
            for r in concept_standards
        ],
        "skill_concept_links": [
            {"skill_code": r.skill_code, "concept_code": r.concept_code,
             "tenant_id": r.tenant_id}
            for r in skill_concepts
        ],
        "release": _release_dict(release) if release is not None else None,
    }


def list_releases(db: Session, *, tenant_id: int = PLATFORM_TENANT_ID,
                  limit: int = 20, exact: bool = False
                  ) -> list[dict[str, Any]]:
    """发布历史。

    `exact=False`（默认）沿用「平台 ∪ 本租户」的宽口径；管理页按选定范围
    查看时传 `exact=True`，避免平台发布混进某租户的发布记录。
    """
    condition = (_scope(KgOntologyRelease.tenant_id, tenant_id)
                 if not exact
                 else KgOntologyRelease.tenant_id == int(tenant_id))
    rows = db.scalars(
        select(KgOntologyRelease)
        .where(condition)
        .order_by(KgOntologyRelease.id.desc())
        .limit(max(1, min(int(limit), 100)))
    ).all()
    return [_release_dict(row) for row in rows]
