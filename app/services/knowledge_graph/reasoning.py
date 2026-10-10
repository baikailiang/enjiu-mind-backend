"""防御性 Graph-RAG 推理引擎（模块 5）。

面向学生/教师的自然语言提问（"我学了某某课，想面某某岗位，我还差什么技能？
当前课程是否脱节？"）：

1. **证据链收集**：Cypher 全程 `OPTIONAL MATCH`——某门课缺实训
   （PracticumProject 为 Null）、某知识点未对齐标准（RESOLVED_TO 缺失）时
   链条不断裂，缺失项以 null 进结果；双驱动（Neo4j 原生 Cypher / Mock
   等价遍历）同一语义。证据同时召回：学生基线 + 课程覆盖技能 + 实训工具 +
   目标岗位硬性标准技能。
2. **Gap 计算**：岗位要求概念集 −（课程覆盖概念 ∪ 学生已掌握概念），
   Python 集合差（确定性，不依赖 LLM 算术）。
3. **LLM 推理**：四段式 Prompt（肯定基线 / 严密推导差距 / 工具脱节诊断 /
   可执行的选课与实训建议），证据链 JSON 注入；无可用 LLM 时降级返回
   纯规则结果（answer 为空 + 提示），接口不失败。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from app.core.config import settings
from app.services.knowledge_graph.store import MockGraph, Neo4jGraph, get_graph

log = logging.getLogger(__name__)


# ═══════════════ 证据链（防御性 OPTIONAL MATCH） ══════════════════════════

# Neo4j 版：一条 Cypher 同时召回四类证据；所有 OPTIONAL MATCH 保证
# 缺实训 / 缺对齐 / 缺基线时整条链不断裂
_EVIDENCE_CYPHER = """
MATCH (jr:JobRole) WHERE jr.tenant_id = $tenant AND jr.name CONTAINS $role_kw
WITH jr LIMIT 2
OPTIONAL MATCH (jr)<-[:QUALIFIES]-(rs:RequiredSkill)
OPTIONAL MATCH (rs)<-[:MANDATES]-(std:IndustryStandard)
OPTIONAL MATCH (std)<-[:ALIGNS_WITH]-(concept:IndustrySkillConcept)
WITH jr,
     collect(DISTINCT {skill: rs.name, level: rs.competency_level,
                       standard: std.name,
                       concept: concept.name, concept_id: concept.id}) AS required
OPTIONAL MATCH (student:Student {tenant_id: $tenant, student_no: $student_no})
OPTIONAL MATCH (student)-[:CURRENT_COMPETENCY]->(base:CompetencyBaseline)
OPTIONAL MATCH (student)-[:HAS_ENROLLMENT]->(major:ProgramMajor)
WITH jr, required, student,
     base { .mastered_skills, .tir_score, .last_updated } AS baseline, major
RETURN jr.name AS job_role, jr.level AS job_level, required,
       student.name AS student_name, baseline,
       major.name AS major_name
"""


async def _evidence_neo4j(graph: Neo4jGraph, *, tenant_id: int, role_kw: str,
                          student_no: str) -> list[dict[str, Any]]:
    rows = graph.run(_EVIDENCE_CYPHER, tenant=tenant_id, role_kw=role_kw,
                     student_no=student_no)
    out = []
    for row in rows:
        record = dict(row)
        record["required"] = [
            item for item in (record.get("required") or [])
            if item and item.get("skill")
        ]
        out.append(record)
    return out


def _evidence_mock(graph: MockGraph, *, tenant_id: int, role_kw: str,
                   student_no: str) -> list[dict[str, Any]]:
    """Mock 等价遍历（OPTIONAL MATCH 语义：缺失节点给 null，不抛错）。"""
    roles = [
        n for n in graph.all_nodes(tenant_id=tenant_id, label="JobRole", limit=100)
        if role_kw in (n.get("name") or "")
    ][:2]
    out = []
    for role in roles:
        required = []
        for rs in graph.neighbors(label="JobRole", node_id=role["id"],
                                  tenant_id=tenant_id, rel="QUALIFIES",
                                  direction="in", limit=100):
            for skill in rs.get("_neighbors", []):
                item = {"skill": skill.get("name"),
                        "level": skill.get("competency_level"),
                        "standard": None, "concept": None, "concept_id": None}
                std_rows = graph.neighbors(
                    label="RequiredSkill", node_id=skill["id"],
                    tenant_id=tenant_id, rel="MANDATES",
                    direction="in", limit=10)
                for std in (std_rows[0].get("_neighbors", []) if std_rows else []):
                    item["standard"] = std.get("name")
                    if item["concept"]:
                        continue  # 已锚定到一个标准概念即可
                    concept_rows = graph.neighbors(
                        label="IndustryStandard", node_id=std["id"],
                        tenant_id=tenant_id, rel="ALIGNS_WITH",
                        direction="in", limit=50)
                    for concept_node in (concept_rows or []):
                        for c in concept_node.get("_neighbors", []):
                            item["concept"] = c.get("name")
                            item["concept_id"] = c.get("id")
                            break
                        if item["concept"]:
                            break
                required.append(item)
        student_rows = graph.all_nodes(tenant_id=tenant_id, label="Student", limit=500)
        student = next((s for s in student_rows
                        if s.get("student_no") == student_no), None)
        baseline, major_name = None, None
        if student:
            bases = graph.neighbors(label="Student", node_id=student["id"],
                                    tenant_id=tenant_id,
                                    rel="CURRENT_COMPETENCY", limit=5)
            for base in (bases[0].get("_neighbors") if bases else []):
                baseline = {"mastered_skills": base.get("mastered_skills"),
                            "tir_score": base.get("tir_score"),
                            "last_updated": base.get("last_updated")}
            majors = graph.neighbors(label="Student", node_id=student["id"],
                                     tenant_id=tenant_id, rel="HAS_ENROLLMENT",
                                     limit=5)
            for major in (majors[0].get("_neighbors") if majors else []):
                major_name = major.get("name")
        out.append({
            "job_role": role.get("name"), "job_level": role.get("level"),
            "required": required,
            "student_name": (student or {}).get("name"),
            "baseline": baseline, "major_name": major_name,
        })
    return out


def _course_coverage(graph, *, tenant_id: int, course_names: list[str]) -> list[dict]:
    """每门课的覆盖证据：知识点 -> 对齐概念；实训 -> 工具。全部 OPTIONAL。"""
    coverage = []
    for name in course_names:
        entry: dict[str, Any] = {"course": name, "found": False,
                                 "knowledge_points": [], "practicums": []}
        if isinstance(graph, Neo4jGraph):
            rows = graph.run(
                "MATCH (c:CourseInstance {tenant_id: $t}) WHERE c.name CONTAINS $kw "
                "WITH c LIMIT 1 "
                "OPTIONAL MATCH (c)-[:CONTAINS]->(k:KnowledgePoint) "
                "OPTIONAL MATCH (k)-[:RESOLVED_TO]->(concept:IndustrySkillConcept) "
                "OPTIONAL MATCH (c)-[:PRACTICED_BY]->(pp:PracticumProject) "
                "OPTIONAL MATCH (pp)-[:USES]->(tool:ToolTechnology) "
                "RETURN c.name AS course, c.id AS course_id, k.name AS kp, "
                "concept.name AS concept, pp.name AS practicum, "
                "pp.duration_hours AS hours, tool.name AS tool",
                t=tenant_id, kw=name)
            if rows:
                entry["found"] = True
                practicum_map: dict[str, dict] = {}
                for row in rows:
                    if row.get("kp"):
                        entry["knowledge_points"].append(
                            {"name": row["kp"],
                             "concept": row.get("concept"),
                             "aligned": bool(row.get("concept"))})
                    if row.get("practicum"):
                        slot = practicum_map.setdefault(
                            row["practicum"],
                            {"name": row["practicum"],
                             "duration_hours": row.get("hours"), "tools": []})
                        if row.get("tool"):
                            slot["tools"].append(row["tool"])
                entry["practicums"] = list(practicum_map.values())
        else:
            matches = graph.neighbors(label="CourseInstance", tenant_id=tenant_id,
                                      rel="CONTAINS", limit=500)
            course_node = next(
                (n for n in matches if name in (n.get("name") or "")), None)
            if course_node:
                entry["found"] = True
                for kp in course_node.get("_neighbors", []):
                    concept = None
                    kp_rows = graph.neighbors(label="KnowledgePoint",
                                              node_id=kp["id"],
                                              tenant_id=tenant_id,
                                              rel="RESOLVED_TO", limit=5)
                    if kp_rows and kp_rows[0].get("_neighbors"):
                        concept = kp_rows[0]["_neighbors"][0].get("name")
                    entry["knowledge_points"].append(
                        {"name": kp.get("name"), "concept": concept,
                         "aligned": bool(concept)})
                pp_rows = graph.neighbors(label="CourseInstance",
                                          node_id=course_node["id"],
                                          tenant_id=tenant_id,
                                          rel="PRACTICED_BY", limit=20)
                for pp in (pp_rows[0].get("_neighbors") if pp_rows else []):
                    tools = []
                    tool_rows = graph.neighbors(label="PracticumProject",
                                                node_id=pp["id"],
                                                tenant_id=tenant_id,
                                                rel="USES", limit=20)
                    if tool_rows:
                        tools = [t.get("name")
                                 for t in tool_rows[0].get("_neighbors", [])]
                    entry["practicums"].append(
                        {"name": pp.get("name"),
                         "duration_hours": pp.get("duration_hours"),
                         "tools": tools})
        coverage.append(entry)
    return coverage


# ═══════════════ Gap 计算（确定性集合差） ═════════════════════════════════


def compute_gap(evidence: list[dict], coverage: list[dict]) -> dict[str, Any]:
    required_concepts: dict[str, dict] = {}
    for record in evidence:
        for item in record.get("required", []):
            concept = item.get("concept")
            if concept:
                required_concepts[concept] = item
    covered: set[str] = set()
    unaligned_points: list[str] = []
    for course in coverage:
        for kp in course.get("knowledge_points", []):
            if kp.get("concept"):
                covered.add(kp["concept"])
            else:
                unaligned_points.append(
                    f"{course['course']}·{kp.get('name')}")
    baseline_mastered: list[str] = []
    for record in evidence:
        base = record.get("baseline") or {}
        baseline_mastered.extend(base.get("mastered_skills") or [])
    covered.update(baseline_mastered)
    gap = [required_concepts[c] for c in sorted(set(required_concepts) - covered)]
    return {
        "required_concepts": sorted(required_concepts),
        "covered_concepts": sorted(covered),
        "gap_concepts": gap,
        "unaligned_points": unaligned_points,
        "baseline_mastered": baseline_mastered,
    }


# ═══════════════ LLM 推理（Prompt 模板） ═════════════════════════════════

_REASONING_PROMPT = """你是产教融合领域的学业与就业指导专家。下面给你一份来自学校知识图谱的**证据链**（学生基线、已修课程覆盖的技能、实训项目与工具、目标岗位的硬性标准技能），以及学生的原始问题。请严格依据证据回答，证据里没有的不要编造。

【证据链（JSON）】
{evidence}

【学生/教师的问题】
{question}

【回答结构（四段，依次输出）】
1. **已有基线**：肯定学生当前已具备的课程与技能（来自基线与课程覆盖），逐项列出依据。
2. **技能差距分析**：对照岗位硬性技能要求，逐条说明已覆盖 / 存在差距的技能，差距项必须标注它来自哪个标准（如《JavaWeb应用开发职业技能等级标准（中级）》）。
3. **实训工具脱节诊断**：把课程实训实际使用的工具清单与岗位标准技能要求对比，指出哪些工具训练不足或缺失（若实训信息缺失，明确说明"该课程暂无实训记录"而不是猜测）。
4. **弥补方案**：给出可执行的选课与实训建议（按优先级排序），每条建议对应到上面的具体差距项。

要求：用中文；结论后面用【依据】标注来源（课程/标准/基线）；未对齐到标准的知识点如实说明"尚未对标"。
"""


async def gap_analysis(
    db, *, tenant_id: int, question: str, course_names: list[str],
    target_job_role: str, student_no: str = "",
) -> dict[str, Any]:
    """端到端推理：证据链 -> Gap -> LLM 四段式回答。永不抛异常（降级返回）。"""
    graph = get_graph()
    role_kw = target_job_role.strip() or "工程师"
    if isinstance(graph, Neo4jGraph):
        evidence = await _evidence_neo4j(
            graph, tenant_id=tenant_id, role_kw=role_kw,
            student_no=student_no or "__none__")
    else:
        evidence = _evidence_mock(
            graph, tenant_id=tenant_id, role_kw=role_kw,
            student_no=student_no or "__none__")
    coverage = _course_coverage(graph, tenant_id=tenant_id, course_names=course_names)
    gap = compute_gap(evidence, coverage)

    evidence_bundle = {
        "target_role": role_kw,
        "role_evidence": evidence,
        "course_coverage": coverage,
        "gap_analysis": gap,
    }
    answer: Optional[str] = None
    model = ""
    try:
        from app.core.workflow_engine.executors.llm import chat_completion
        from app.services.rag_chat_service import resolve_chat_llm

        llm = resolve_chat_llm(db, tenant_id=tenant_id)
        prompt = _REASONING_PROMPT.format(
            evidence=json.dumps(evidence_bundle, ensure_ascii=False, indent=1),
            question=question,
        )
        text, _usage, _finish = await chat_completion(
            llm, [{"role": "user", "content": prompt}],
            temperature=0.2, max_tokens=settings.RAG_MAX_TOKENS * 2,
            timeout=float(settings.RAG_TIMEOUT), stream=False,
            emit_delta=lambda _t: None,
        )
        answer, model = text, llm.model
    except Exception as exc:  # noqa: BLE001 - LLM 缺失/失败降级为纯规则结果
        log.warning("图谱推理 LLM 不可用，返回规则结果：%s", exc)

    return {
        "question": question,
        "target_job_role": role_kw,
        "evidence": evidence_bundle,
        "answer": answer,
        "model": model,
        "degraded": answer is None,
        "degraded_reason": None if answer else "未配置可用的大模型（模型中心→深度思考）",
    }
