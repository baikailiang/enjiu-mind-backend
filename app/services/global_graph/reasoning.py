"""全局宏观检索与战略分析问答（模块 4，Reduce 阶段）。

Map：按问题意图并行加载相关的 :CommunityReport / :KnowledgeCluster 摘要
（关键词召回 + 层级覆盖，上限 GLOBAL_KGRAPH_MAX_REPORTS 份）；
Reduce：多份结构化社区报告组装成 Prompt 上下文，LLM 融合成全校宏观维度
战略诊断（共性总结 / 技术重叠度 / 全校性脱节漏洞 / 专业集群建设建议）。
LLM 不可用时降级返回规则拼接的报告集，接口不失败。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

from app.core.config import settings
from app.services.global_graph.store import (
    GlobalGraphError,
    get_global_store,
)

log = logging.getLogger(__name__)

_REDUCE_PROMPT = """你是高校教学战略诊断专家（面向教务处长/院长/专业带头人）。下面是全校教学资料经语义聚类与层次社区分析后的多份【社区报告】摘要，以及管理者的宏观问题。请严格依据报告证据，输出一份覆盖全校宏观维度的战略诊断报告，分四节：

1. **开设共性总结**：各专业/课程群普遍开设的方向与内容（从报告归纳）。
2. **核心技术重叠度**：不同专业间重复建设的技术模块与可共享资源。
3. **全校性脱节漏洞**：报告共性指出的教学薄弱环节、实训技术栈滞后点、未覆盖的产业新技能（含预警簇）。
4. **专业集群建设建议**：按优先级给出可落地的改进与资源调整建议，每条标注依据来源。

要求：中文；结论后用【依据：报告标题】标注；报告未提及的不要编造。

【社区报告证据（JSON）】
{reports}

【管理者的问题】
{question}
"""


def _keywords(question: str) -> list[str]:
    """问题意图的关键词抽取（轻量：领域词表 + 2 字以上词切分兜底）。"""
    domain_terms = (
        "云计算", "微服务", "容器", "Docker", "Kubernetes", "Linux", "运维",
        "前端", "后端", "Java", "Python", "Vue", "数据库", "测试", "自动化",
        "大数据", "数据仓库", "人工智能", "机器学习", "深度学习", "数据标注",
        "机器人", "PLC", "智能制造", "自动化控制", "数控", "工业互联网",
        "实训", "课程", "专业", "培养方案", "安全", "网络",
    )
    picked = [term for term in domain_terms if term.lower() in question.lower()]
    if not picked:
        picked = [word for word in question.split()
                  if len(word) >= 2][:4]
    return picked


async def macro_analysis(
    db, *, tenant_id: int, question: str, top_communities: Optional[int] = None,
) -> dict[str, Any]:
    """全局宏观问答：Map（并行加载报告）-> Reduce（LLM 融合战略诊断）。"""
    store = get_global_store()
    limit = top_communities or settings.GLOBAL_KGRAPH_MAX_REPORTS

    # ── Map：并行加载社区报告与预警簇 ────────────────────────────────
    keywords = _keywords(question)
    loop = asyncio.get_running_loop()
    reports_task = loop.run_in_executor(
        None, lambda: store.list_reports(tenant_id=tenant_id, limit=limit * 2))
    alerts_task = loop.run_in_executor(
        None, lambda: store.list_alerts(tenant_id=tenant_id))
    all_reports, alert_clusters = await asyncio.gather(reports_task, alerts_task)

    # 关键词相关性排序（命中多的优先），不足时按 L2 课程群报告优先补齐
    def relevance(report: dict) -> int:
        text = f"{report.get('title') or ''}{report.get('findings') or ''}"
        return sum(1 for kw in keywords if kw.lower() in text.lower())

    ranked = sorted(all_reports, key=lambda r: (-relevance(r), r.get("level") or 0))
    selected = ranked[:limit]

    evidence = {
        "communities": [
            {"title": r.get("title"), "level": r.get("level"),
             "findings": (r.get("findings") or "")[:600],
             "weakness_gap": r.get("weakness_gap")}
            for r in selected
        ],
        "uncovered_skill_alerts": [
            {"cluster": c.get("name"), "summary": (c.get("summary") or "")[:300]}
            for c in alert_clusters[:10]
        ],
    }

    if not selected and not alert_clusters:
        return {"question": question, "evidence": evidence, "answer": None,
                "degraded": True,
                "degraded_reason": "全局图谱尚未构建或无可用社区报告，"
                                   "请先执行 /global-kgraph/build"}

    # ── Reduce：LLM 融合战略诊断 ─────────────────────────────────────
    answer: Optional[str] = None
    model = ""
    try:
        from app.core.workflow_engine.executors.llm import chat_completion
        from app.services.rag_chat_service import resolve_chat_llm

        llm = resolve_chat_llm(db, tenant_id=tenant_id)
        prompt = _REDUCE_PROMPT.format(
            reports=json.dumps(evidence, ensure_ascii=False, indent=1),
            question=question)
        text, _usage, _finish = await chat_completion(
            llm, [{"role": "user", "content": prompt}],
            temperature=0.2, max_tokens=settings.RAG_MAX_TOKENS * 2,
            timeout=float(settings.RAG_TIMEOUT), stream=False,
            emit_delta=lambda _t: None)
        answer, model = text, llm.model
    except Exception as exc:  # noqa: BLE001 - LLM 缺失降级为证据集
        log.warning("宏观 Reduce LLM 不可用，返回规则结果：%s", exc)

    return {
        "question": question,
        "keywords": keywords,
        "evidence": evidence,
        "answer": answer,
        "model": model,
        "degraded": answer is None,
        "degraded_reason": None if answer else
            "未配置可用的大模型（模型中心→深度思考）；以上为规则聚合的证据集",
    }


def build_status(tenant_id: int) -> dict[str, Any]:
    """工作区与图库状态（调试/运维）。"""
    from app.services.global_graph import pipeline

    store = get_global_store()
    centroids = pipeline.load_centroids(tenant_id)
    reports = store.list_reports(tenant_id=tenant_id, limit=1000)
    alerts = store.list_alerts(tenant_id=tenant_id)
    levels: dict[int, int] = {}
    for report in reports:
        level = report.get("level")
        levels[int(level)] = levels.get(int(level), 0) + 1
    return {
        "workspace": str(pipeline.workspace_dir(tenant_id)),
        "centroids": {"k": int(centroids.shape[0]),
                      "dim": int(centroids.shape[1])} if centroids is not None
                else None,
        "clusters": len(store.list_clusters(tenant_id=tenant_id, limit=1000)),
        "reports_by_level": levels,
        "alerts": len(alerts),
        "store": store.health(),
    }
