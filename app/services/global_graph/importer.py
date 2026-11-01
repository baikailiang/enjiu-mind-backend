"""把一次导入抽出的课程结构喂进全局宏观图谱（导入链路的接入点）。

与 `/global-kgraph/build` 的分工：那个是「手工传语料的全量冷启动」，这里是
**导入自动触发**，让两套图谱在同一次 `enable_kg` 里一起长起来：

- 该租户还没有聚类中心 → **冷启动**（拟合 + 归档 + 簇摘要 + 层次社区），把图谱立起来；
- 已经有了 → **增量分流**（≥ 阈值归簇、< 阈值开新簇并打脱节预警），随每次导入累积。

**为什么喂「课程」而不是文档原文**：宏观图谱要的是「全校 / 全行业的知识布局」，
一门课一条文本（课程名 + 它名下的知识点 / 实训 / 工具）既高信噪、数量又有界 ——
一次导入通常几门课，不会像逐段喂原文那样把图谱炸成上百个单点簇。
`/build` 仍然接受任意语料，粒度由调用方决定。

⚠️ 与微观图谱同一约定：**本模块不抛异常**。构建失败绝不能影响导入主流程，
失败原因原样放进返回值的 `errors` 里，由任务结果暴露出去。
"""
from __future__ import annotations

import logging
from typing import Any, Optional, Sequence

from app.services.global_graph import pipeline, summarizer

log = logging.getLogger(__name__)

# 冷启动至少要两条文本：MiniBatchKMeans 的簇数下限是 2（见 pipeline.resolve_k），
# 1 条样本聚不成 2 簇会直接报错
MIN_IMPORT_TEXTS = 2
# 单次导入最多喂多少条课程文本，兜住超大文档把一次导入拖成分钟级
MAX_IMPORT_TEXTS = 200
# 导入侧的文本是 LLM 抽取 + 白名单清洗后的干净数据，不该套教学大纲那套 30 字闸门
# （「Web前端开发；知识点：Vue组件化开发」只有 21 字，是正常内容，不是页眉）
MIN_IMPORT_TEXT_CHARS = 6


def course_texts(
    *,
    courses: Sequence[dict],
    knowledge_points: Sequence[dict],
    practicums: Sequence[dict],
    tools: Sequence[dict],
) -> list[str]:
    """一门课一条文本：课程名 + 它名下的知识点 / 实训 / 工具。

    课程名本身往往很短（「Java程序设计」），单喂它既过不了去噪的长度闸门、
    也没有聚类价值；把该课的知识点与实训工具拼进来，一条文本才真正代表
    「这门课教什么」，也才和宏观图谱的「课程群」语义对得上。
    """
    def _group(items: Sequence[dict], key: str, value: str) -> dict[str, list[str]]:
        grouped: dict[str, list[str]] = {}
        for item in items:
            name = str(item.get(value) or "").strip()
            if name:
                grouped.setdefault(str(item.get(key) or "").strip(), []).append(name)
        return grouped

    kp_by_course = _group(knowledge_points, "course", "name")
    practicum_by_course = _group(practicums, "course", "name")
    tool_by_practicum = _group(tools, "practicum", "name")

    texts: list[str] = []
    for course in courses:
        name = str(course.get("name") or "").strip()
        if not name:
            continue
        parts = [name]
        points = kp_by_course.get(name) or []
        if points:
            parts.append("知识点：" + "、".join(points))
        practicum_names = practicum_by_course.get(name) or []
        if practicum_names:
            parts.append("实训：" + "、".join(practicum_names))
            tool_names = sorted({
                tool
                for practicum in practicum_names
                for tool in (tool_by_practicum.get(practicum) or [])
            })
            if tool_names:
                parts.append("工具：" + "、".join(tool_names))
        texts.append("；".join(parts))
    return texts


def build_from_import(
    db: Any, *, tenant_id: int, texts: list[str], source_name: str = "导入自动构建",
) -> dict[str, Any]:
    """导入触发的全局图谱构建。返回可直接塞进任务结果的一段摘要（**永不抛异常**）。"""
    try:
        clean = pipeline.denoise_chunks(
            texts, min_chars=MIN_IMPORT_TEXT_CHARS)[:MAX_IMPORT_TEXTS]
        if len(clean) < MIN_IMPORT_TEXTS:
            return {
                "status": "skipped",
                "texts": len(clean),
                "min_texts": MIN_IMPORT_TEXTS,
                "reason": (
                    f"本次只识别到 {len(clean)} 门课程，"
                    f"未达到全局宏观图谱所需的 {MIN_IMPORT_TEXTS} 门课程，已跳过"
                ),
            }

        vectors = pipeline.embed_texts(clean)
        if len(vectors) != len(clean):
            raise RuntimeError(
                f"向量条数与文本不一致：文本 {len(clean)} 条，向量 {len(vectors)} 条")

        errors: list[str] = []
        centroids = pipeline.load_centroids(tenant_id)
        if centroids is None:
            # 首次：把图谱立起来
            fit = pipeline.fit_streaming(vectors, tenant_id=tenant_id)
            labels, _ = pipeline.assign_clusters(vectors, fit["centroids"])
            buckets = pipeline.archive_clusters(tenant_id, clean, labels)
            summary = summarizer.summarize_clusters(
                db, tenant_id=tenant_id, buckets=buckets)
            hierarchy = summarizer.build_community_hierarchy(
                db, tenant_id=tenant_id, centroids=fit["centroids"])
            errors += [str(item.get("error")) for item in
                       (summary.get("errors") or [])]
            return {
                "status": "built", "mode": "cold_start", "texts": len(clean),
                "clusters": fit["k"],
                "summarized": summary.get("summarized"),
                "llm_calls": summary.get("llm_calls"),
                "hierarchy_levels": hierarchy.get("hierarchy_levels"),
                "errors": errors,
            }

        # 已有聚类中心：增量并进去（≥阈值归簇 / <阈值开新簇 + 预警）
        routed = summarizer.route_new_texts(
            db, tenant_id=tenant_id, texts=clean, vectors=vectors,
            source_name=source_name)
        return {
            "status": "built", "mode": "incremental", "texts": len(clean),
            "clusters": int(centroids.shape[0]),
            "assigned": len(routed.get("assigned") or []),
            "new_clusters": len(routed.get("new_clusters") or []),
            "alerts": len(routed.get("alerts") or []),
            "errors": errors,
        }
    except Exception as exc:  # noqa: BLE001 - 图谱失败绝不拖垮导入主流程
        message = f"{type(exc).__name__}: {exc}"
        log.exception("全局图谱构建失败：tenant=%s", tenant_id)
        return {"status": "failed", "error": message[:500], "errors": [message[:300]]}


def build_for_task(
    db: Any, *, tenant_id: int, extraction: Any,
) -> Optional[dict[str, Any]]:
    """`ingestion.build_for_task` 的便捷入口：从抽取结果里挑出课程文本再构建。"""
    texts = course_texts(
        courses=extraction.courses,
        knowledge_points=extraction.knowledge_points,
        practicums=extraction.practicums,
        tools=extraction.tools,
    )
    if not texts:
        return None
    return build_from_import(db, tenant_id=tenant_id, texts=texts)
