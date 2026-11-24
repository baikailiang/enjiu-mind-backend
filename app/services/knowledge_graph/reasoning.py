"""防御性 Graph-RAG 推理引擎（模块 5）。

面向学生/教师的自然语言提问（"我学了某某课，想面某某岗位，我还差什么技能？
当前课程是否脱节？"）：

1. **证据链收集**：Cypher 全程 `OPTIONAL MATCH`——某门课缺实训
   （PracticumProject 为 Null）、某知识点未对齐标准（RESOLVED_TO 缺失）时
   链条不断裂，缺失项以 null 进结果。证据同时召回：学生基线 + 课程覆盖技能 +
   实训工具 + 目标岗位硬性标准技能。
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
from app.services.knowledge_graph.store import Neo4jGraph, get_graph

log = logging.getLogger(__name__)


# ═══════════════ 证据链（防御性 OPTIONAL MATCH） ══════════════════════════

# Neo4j 版：一条 Cypher 同时召回四类证据；所有 OPTIONAL MATCH 保证
# 缺实训 / 缺对齐 / 缺基线时整条链不断裂。
# ⚠️ 静态层可见范围 = 平台级（tenant_id=0）∪ 本租户：平台词表人人可见，
# 租户自定义的标准/岗位/技能/概念只对创建它的租户出现。关系也带同样的条件，
# 否则 A 校给平台技能挂的私有关系会出现在 B 校的证据链里。
# ⚠️ 岗位要求概念优先取「技能 -> 概念」直接映射；该技能没有映射时才回退到
# 「标准 -> 概念」，既保住存量数据，又避免把整个标准的概念都算成岗位要求。
# 已废弃（非 published）的标准整条跳过，不再参与差距计算。
# ⚠️ **图谱里没有 visibility/owner/scope 属性**（写入只带 tenant_id），所以「可见范围」
# 只能在读侧按**节点 id 里的来源库**（`kb{kb_id}:...`）剪：$kb_prefixes 是调用方
# 可见知识库 id 拼出的前缀列表，`ProgramMajor` 也带同款前缀，同样要剪。
_EVIDENCE_CYPHER = """
MATCH (jr:JobRole)
  WHERE jr.name CONTAINS $role_kw
    AND (coalesce(jr.tenant_id, 0) = 0 OR jr.tenant_id = $tenant)
WITH jr LIMIT 2
OPTIONAL MATCH (jr)<-[qr:QUALIFIES]-(rs:RequiredSkill)
  WHERE (coalesce(qr.tenant_id, 0) = 0 OR qr.tenant_id = $tenant)
    AND (coalesce(rs.tenant_id, 0) = 0 OR rs.tenant_id = $tenant)
OPTIONAL MATCH (std)-[mr:MANDATES]->(rs)
  WHERE (coalesce(mr.tenant_id, 0) = 0 OR mr.tenant_id = $tenant)
    AND (coalesce(std.tenant_id, 0) = 0 OR std.tenant_id = $tenant)
OPTIONAL MATCH (rs)-[dr:REQUIRES_CONCEPT]->(dc:IndustrySkillConcept)
  WHERE (coalesce(dr.tenant_id, 0) = 0 OR dr.tenant_id = $tenant)
    AND (coalesce(dc.tenant_id, 0) = 0 OR dc.tenant_id = $tenant)
WITH jr, rs, std,
     (std IS NULL OR std.status IS NULL OR std.status = 'published') AS std_active,
     [x IN collect(DISTINCT {concept: dc.name, concept_id: dc.id})
      WHERE x.concept IS NOT NULL] AS direct_concepts
OPTIONAL MATCH (std)<-[ar:ALIGNS_WITH]-(ac:IndustrySkillConcept)
  WHERE (coalesce(ar.tenant_id, 0) = 0 OR ar.tenant_id = $tenant)
    AND (coalesce(ac.tenant_id, 0) = 0 OR ac.tenant_id = $tenant)
WITH jr, rs, std, std_active, direct_concepts,
     [x IN collect(DISTINCT {concept: ac.name, concept_id: ac.id})
      WHERE x.concept IS NOT NULL] AS standard_concepts
WITH jr,
     [x IN collect(DISTINCT {
        skill: rs.name, level: rs.competency_level, standard: std.name,
        concepts: CASE WHEN std_active THEN
            CASE WHEN size(direct_concepts) > 0 THEN direct_concepts
                 ELSE standard_concepts END
          ELSE [] END
      }) WHERE x.skill IS NOT NULL AND size(x.concepts) > 0] AS required
OPTIONAL MATCH (student:Student {tenant_id: $tenant, student_no: $student_no})
OPTIONAL MATCH (student)-[:CURRENT_COMPETENCY]->(base:CompetencyBaseline)
OPTIONAL MATCH (student)-[:HAS_ENROLLMENT]->(major:ProgramMajor)
  WHERE any(p IN $kb_prefixes WHERE major.id STARTS WITH p)
WITH jr, required, student,
     base { .mastered_skills, .tir_score, .last_updated } AS baseline, major
RETURN jr.name AS job_role, jr.level AS job_level, required,
       student.name AS student_name, baseline,
       major.name AS major_name
"""


def kb_prefixes(kb_ids: "list[int] | tuple[int, ...]") -> list[str]:
    """可见知识库 id → 图谱节点 id 前缀（`kb7:`）。

    动态层节点的 id 由 `ingestion._ids()` 生成，一律以 `kb{kb_id}:` 开头，
    所以用前缀就能在图谱查询里精确圈定「来自哪些库」。
    """
    return [f"kb{int(i)}:" for i in kb_ids]


async def _evidence_neo4j(graph: Neo4jGraph, *, tenant_id: int, role_kw: str,
                          student_no: str, kb_prefixes: list[str]) -> list[dict[str, Any]]:
    rows = graph.run(_EVIDENCE_CYPHER, tenant=tenant_id, role_kw=role_kw,
                     student_no=student_no, kb_prefixes=kb_prefixes)
    out = []
    for row in rows:
        record = dict(row)
        required = []
        for item in record.get("required") or []:
            if not item or not item.get("skill"):
                continue
            for concept in item.get("concepts") or []:
                if not concept.get("concept"):
                    continue
                required.append({
                    "skill": item.get("skill"),
                    "level": item.get("level"),
                    "standard": item.get("standard"),
                    "concept": concept.get("concept"),
                    "concept_id": concept.get("concept_id"),
                })
        record["required"] = required
        out.append(record)
    return out


def _course_coverage(
    graph, *, tenant_id: int, course_names: list[str], kb_prefixes: list[str]
) -> list[dict]:
    """每门课的覆盖证据：知识点 -> 对齐概念；实训 -> 工具。全部 OPTIONAL。

    `kb_prefixes` 只放**调用方可见**的知识库前缀：课程名是自由文本、用 CONTAINS
    模糊匹配，不加这层的话同租户任何人报一个课程名就能读到别人 PRIVATE 库里的
    课程 / 知识点 / 实训 / 工具。
    """
    coverage = []
    for name in course_names:
        entry: dict[str, Any] = {"course": name, "found": False,
                                 "knowledge_points": [], "practicums": []}
        rows = graph.run(
            "MATCH (c:CourseInstance {tenant_id: $t}) WHERE c.name CONTAINS $kw "
            "AND any(p IN $kb_prefixes WHERE c.id STARTS WITH p) "
            "WITH c LIMIT 1 "
            "OPTIONAL MATCH (c)-[cr:CONTAINS]->(k:KnowledgePoint)"
            "  WHERE cr.tenant_id = $t AND k.tenant_id = $t "
            "OPTIONAL MATCH (k)-[rr:RESOLVED_TO]->(concept:IndustrySkillConcept)"
            "  WHERE rr.tenant_id = $t "
            "    AND (coalesce(concept.tenant_id, 0) = 0 OR concept.tenant_id = $t) "
            "OPTIONAL MATCH (c)-[pr:PRACTICED_BY]->(pp:PracticumProject)"
            "  WHERE pr.tenant_id = $t AND pp.tenant_id = $t "
            "OPTIONAL MATCH (pp)-[ur:USES]->(tool:ToolTechnology)"
            "  WHERE ur.tenant_id = $t AND tool.tenant_id = $t "
            "RETURN c.name AS course, c.id AS course_id, k.name AS kp, "
            "concept.name AS concept, pp.name AS practicum, "
            "pp.duration_hours AS hours, tool.name AS tool",
            t=tenant_id, kw=name, kb_prefixes=kb_prefixes)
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
        # 空 gap 有两种含义：真的都覆盖了 / 岗位根本没收录。前端与 LLM 都要能区分
        "no_ontology_coverage": ontology_coverage_missing(evidence),
    }


def ontology_coverage_missing(evidence: list[dict]) -> bool:
    """目标岗位没有任何**可参与差距计算的标准概念**。

    岗位可能根本没收录，也可能收录了技能要求、但这些技能没有对齐到概念 ——
    两种情况下 `gap_concepts` 都是空列表，而空列表会被读成「没有差距」。
    这里把「根本无法比较」与「比较后无差距」显式区分开，避免 LLM 顺着空证据编差距。
    """
    return not any(
        item.get("concept")
        for record in evidence
        for item in (record.get("required") or [])
    )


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

【重要】若证据链里 `gap_analysis.no_ontology_coverage` 为 true（目标岗位没有可参与差距计算的标准概念：岗位未收录，或已收录但技能未对齐到概念），**不得编造任何技能差距或岗位要求**：第二段直接说明"该岗位暂未纳入标准本体，无法做技能差距分析"，第四段建议管理员补充该岗位标准，不要给出基于猜测的差距项。
"""


async def gap_analysis(
    db, *, tenant_id: int, question: str, course_names: list[str],
    target_job_role: str, student_no: str = "",
    kb_ids: "list[int] | tuple[int, ...]",
) -> dict[str, Any]:
    """端到端推理：证据链 -> Gap -> LLM 四段式回答。永不抛异常（降级返回）。

    **`kb_ids` 是必传的「调用方可见知识库」id 集合**（`permission_service.visible_kb_ids`）。
    图谱侧没有 visibility/owner/scope 属性，只能按节点 id 里的来源库剪；不给默认值
    是刻意的 —— 让漏传变成出声的 TypeError，而不是静默返回别人私有库的内容。
    """
    graph = get_graph()
    role_kw = target_job_role.strip() or "工程师"
    prefixes = kb_prefixes(kb_ids)
    evidence = await _evidence_neo4j(
        graph, tenant_id=tenant_id, role_kw=role_kw,
        student_no=student_no or "__none__", kb_prefixes=prefixes)
    coverage = _course_coverage(
        graph, tenant_id=tenant_id, course_names=course_names, kb_prefixes=prefixes)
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
        "no_ontology_coverage": gap["no_ontology_coverage"],
        "answer": answer,
        "model": model,
        "degraded": answer is None,
        "degraded_reason": None if answer else "未配置可用的大模型（模型中心→深度思考）",
    }
