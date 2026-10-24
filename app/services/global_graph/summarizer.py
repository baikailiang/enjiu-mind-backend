"""簇摘要与层次社区报告生成（模块 2，Map 阶段）+ 增量分流预警（模块 3）。

模块 2：
- 每个高频簇（成员数 >= 阈值）抽代表性切片交给 LLM 生成 600~800 字
  【能力簇结构化分析报告】（学科方向/核心知识点与实训工具/共性薄弱与技术
  滞后点），写入 :KnowledgeCluster；
- 层次社区：对簇中心矩阵再做两层 KMeans（细粒度簇 -> 课程群 -> 专业大类），
  生成 :CommunityReport（level 1/2/3），建 PART_OF_COMMUNITY 与
  HIERARCHY_PARENT 拓扑；
- 哈希比对：簇内容未变（cluster_{id}.txt 的 sha256 一致）则跳过 LLM 摘要，
  Token 成本只花在变化上。

模块 3：
- 新文本向量与 centroids.npy 点积：>= GLOBAL_KGRAPH_ASSIGN_THRESHOLD(0.85)
  归入既有簇并异步触发该簇摘要重写；< 阈值开新簇 K+1、扩展 centroids、
  打 alert="uncovered_industry_skill" 教研预警。
"""
from __future__ import annotations

import hashlib
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from app.core.config import settings
from app.services.global_graph import pipeline
from app.services.global_graph.store import (
    ALERT_UNCOVERED,
    GlobalGraphError,
    get_global_store,
)

log = logging.getLogger(__name__)

# 参与簇摘要的最少成员数（低于此规模的簇不值得花 LLM Token）
MIN_CLUSTER_MEMBERS = 3
# 簇摘要原料抽样上限（控制单次 LLM 输入）
MAX_SAMPLE_CHUNKS = 24
# 顶层（专业大类）社区数
TOP_COMMUNITY_K = 4
# 中层（课程群）社区数比例（相对簇数）
MID_COMMUNITY_RATIO = 6

_SUMMARY_PROMPT = """你是高校教学诊断专家。下面是全校教学资料语义聚类出的一个「能力/知识簇」的代表性文本切片（来自培养方案、课程大纲、实训指导书等）。请为该簇输出一份 {chars} 字左右的结构化分析报告，严格分三节：

【一、学科方向与代表课程】该簇涵盖的学科/专业方向；从切片推断的代表性课程（列 3~6 门）。
【二、核心知识点与实训工具】该簇普遍讲授的核心知识点；教学与实训中普遍使用的工业工具/框架/平台。
【三、共性薄弱与技术滞后点】从切片内容看，该簇教学内容存在的共性薄弱环节、疑似滞后于当前产业实践的技术点（只依据切片，不臆测）。

只输出报告正文（Markdown），不要额外解释。

【簇切片】
{chunks}
"""


def _resolve_llm(db, *, tenant_id: Optional[int] = None):
    """簇摘要用的大模型。

    `tenant_id` 决定归属：摘要写进的是租户自己的全局图谱，模型也得是
    本租户可用的（平台级模型仍然人人可用），避免串用别组织的 API Key。
    """
    from app.services.rag_chat_service import resolve_chat_llm

    return resolve_chat_llm(db, tenant_id=tenant_id)


def _chat_text(messages: list[dict], *, api_base: str, api_key: str,
               model: str) -> str:
    import httpx

    from app.services import dashscope_client, endpoint_router, volces_client, zhipu_client

    # 归属判定 → SDK 模块，一次完成（与摘要服务 / 图谱抽取同构，
    # 判据统一在 endpoint_router，不再各自维护 probe 链）
    client_mod = {
        endpoint_router.KIND_DASHSCOPE_NATIVE: dashscope_client,
        endpoint_router.KIND_ZHIPU: zhipu_client,
        endpoint_router.KIND_VOLCES: volces_client,
    }.get(endpoint_router.classify(api_base).kind)
    if client_mod is not None:
        text, _ = client_mod.text_generation(
            messages, model=model, api_key=api_key, api_base=api_base,
            temperature=0.2)
        return text
    endpoint = api_base.rstrip("/") + "/chat/completions"
    response = httpx.post(
        endpoint,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}"},
        json={"model": model, "messages": messages, "stream": False,
              "temperature": 0.2},
        timeout=settings.RAG_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    choices = payload.get("choices") or []
    message = choices[0].get("message") if choices else {}
    content = message.get("content") if isinstance(message, dict) else None
    text = str(content or "").strip()
    if not text:
        raise RuntimeError("簇摘要模型返回了空内容")
    return text


def _file_hash(path: Path) -> str:
    if not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hash_registry_path(tenant_id: int) -> Path:
    """哈希登记表也按租户分开：簇号在不同租户的语料下含义不同，混在一起会互相顶掉。"""
    return pipeline.workspace_dir(tenant_id) / "cluster_hashes.json"


def _load_hashes(tenant_id: int) -> dict[str, str]:
    import json as _json

    path = _hash_registry_path(tenant_id)
    if not path.is_file():
        return {}
    try:
        return _json.loads(path.read_text(encoding="utf-8"))
    except (TypeError, ValueError):
        return {}


def _save_hashes(tenant_id: int, hashes: dict[str, str]) -> None:
    import json as _json

    _hash_registry_path(tenant_id).write_text(
        _json.dumps(hashes, ensure_ascii=False, indent=1), encoding="utf-8")


def summarize_clusters(
    db, *, tenant_id: int, buckets: dict[int, list[str]],
    progress: Optional[Callable] = None,
) -> dict[str, Any]:
    """Map 阶段：逐簇生成结构化摘要并写图。哈希未变的簇跳过 LLM。

    返回 {summarized, skipped, llm_calls, errors}。

    **errors 不能吞**：以前单簇摘要失败只把原因写进那条簇的 summary 就完了，
    调用方与用户都看不到「这次构建的 LLM 其实坏了」。现在把失败原样收集回传，
    由导入结果 / 接口暴露出去；同时仍然逐簇兜底、不让一次失败掀掉整轮构建。
    """
    store = get_global_store()
    hashes = _load_hashes(tenant_id)
    llm = None
    llm_error: Optional[str] = None
    summarized = skipped = llm_calls = 0
    errors: list[dict[str, Any]] = []

    # 先把「有没有簇真的需要 LLM」算出来：全命中哈希时不必解析模型（省一次查库），
    # 需要时**一次性解析**——解析失败只报一条错，而不是每个簇重复报一遍
    def _needs_llm() -> bool:
        for cluster_id in buckets:
            if len(buckets[cluster_id]) < MIN_CLUSTER_MEMBERS:
                continue
            digest = _file_hash(pipeline.cluster_file_path(tenant_id, cluster_id))
            if hashes.get(str(cluster_id)) != digest:
                return True
        return False

    if _needs_llm():
        try:
            llm = _resolve_llm(db, tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001 - 模型不可用：整体退化，但要报出来
            llm_error = f"{type(exc).__name__}: {exc}"
            errors.append({"scope": "llm", "error": llm_error[:300]})
            log.warning("全局图谱摘要模型不可用，各簇退化为轻量摘要：%s", exc)

    for cluster_id in sorted(buckets):
        members = buckets[cluster_id]
        path = pipeline.cluster_file_path(tenant_id, cluster_id)
        digest = _file_hash(path)
        summary = ""

        if len(members) < MIN_CLUSTER_MEMBERS:
            # 低频簇：不花 LLM，直接以成员首句拼一个轻量说明
            summary = f"低频主题簇（{len(members)} 条切片）：" + "；".join(
                m[:40] for m in members[:3])
        elif hashes.get(str(cluster_id)) == digest:
            # 哈希命中：内容未变，跳过 LLM 摘要（Token 优化红线）
            skipped += 1
            summary = _existing_summary(store, tenant_id, cluster_id) or summary
        elif llm is None:
            # 模型不可用：**保留已有摘要**，别用降级文本把好数据覆盖掉
            # （原因已经进了 errors，调用方能看见）
            summary = _existing_summary(store, tenant_id, cluster_id) or (
                f"（未生成 LLM 摘要：{llm_error}）"
                + "；".join(m[:40] for m in members[:3]))
        else:
            try:
                sample = _sample_members(members)
                summary = _chat_text(
                    [{"role": "user", "content": _SUMMARY_PROMPT.format(
                        chars=settings.GLOBAL_KGRAPH_SUMMARY_CHARS,
                        chunks="\n\n---\n\n".join(sample))}],
                    api_base=llm.api_base, api_key=llm.api_key, model=llm.model)
                llm_calls += 1
                summarized += 1
                hashes[str(cluster_id)] = digest
            except Exception as exc:  # noqa: BLE001 - 单簇失败不拦全局，但要报出来
                message = f"{type(exc).__name__}: {exc}"
                log.warning("簇 %d 摘要失败（跳过）：%s", cluster_id, exc)
                errors.append({"scope": "cluster", "cluster_id": cluster_id,
                               "error": message[:300]})
                summary = f"摘要生成失败：{message}"[:200]
        store.upsert_cluster(
            tenant_id=tenant_id, cluster_id=cluster_id,
            name=f"知识簇 {cluster_id}", summary=summary,
            document_count=len(members), centroid_vector=None)
        if progress:
            progress(len(buckets), cluster_id)

    _save_hashes(tenant_id, hashes)
    return {"summarized": summarized, "skipped": skipped,
            "llm_calls": llm_calls, "errors": errors}


def _sample_members(members: list[str]) -> list[str]:
    """抽样：均匀取至多 MAX_SAMPLE_CHUNKS 条，每条截 500 字。"""
    if len(members) <= MAX_SAMPLE_CHUNKS:
        return [m[:500] for m in members]
    step = len(members) / MAX_SAMPLE_CHUNKS
    picked = [members[int(i * step)][:500] for i in range(MAX_SAMPLE_CHUNKS)]
    return picked


def _existing_summary(store, tenant_id: int, cluster_id: int) -> str:
    try:
        rows = store.list_clusters(tenant_id=tenant_id, limit=1000)
        for row in rows:
            if row.get("cluster_id") == cluster_id:
                return str(row.get("summary") or "")
    except GlobalGraphError:
        pass
    return ""


def build_community_hierarchy(
    db, *, tenant_id: int, centroids: Any,
) -> dict[str, Any]:
    """层次社区：簇中心再聚两层 -> 课程群(L2) -> 专业大类(L3)，
    生成 :CommunityReport 与 PART_OF_COMMUNITY / HIERARCHY_PARENT 拓扑。"""
    from sklearn.cluster import KMeans

    store = get_global_store()
    matrix = np.asarray(centroids, dtype=np.float32)
    k = matrix.shape[0]
    mid_k = max(2, min(k // MID_COMMUNITY_RATIO + 1, 16))
    top_k = max(2, min(TOP_COMMUNITY_K, mid_k))

    unit = pipeline.l2_normalize(matrix)
    mid_model = KMeans(n_clusters=mid_k, random_state=42, n_init=10).fit(unit)
    top_model = KMeans(n_clusters=top_k, random_state=42, n_init=10).fit(
        pipeline.l2_normalize(mid_model.cluster_centers_))

    clusters = store.list_clusters(tenant_id=tenant_id, limit=1000)
    by_id = {c.get("cluster_id"): c for c in clusters}

    for cluster_index in range(k):
        mid_group = int(mid_model.labels_[cluster_index])
        top_group = int(top_model.labels_[mid_group])
        # L1 报告 = 单簇（细粒度主题）
        l1_id = 1000 + cluster_index
        cluster_row = by_id.get(cluster_index) or {}
        store.upsert_report(
            tenant_id=tenant_id, report_id=l1_id,
            title=f"主题簇报告：{cluster_row.get('name') or f'簇 {cluster_index}'}",
            findings=str(cluster_row.get("summary") or "")[:2000],
            weakness_gap="", level=1)
        store.link_cluster_report(tenant_id=tenant_id,
                                  cluster_id=cluster_index, report_id=l1_id)
        # L2 报告 = 课程群
        l2_id = 2000 + mid_group
        store.link_report_parent(tenant_id=tenant_id, child_id=l1_id,
                                 parent_id=l2_id)
        # L3 报告 = 专业大类
        l3_id = 3000 + top_group
        store.link_report_parent(tenant_id=tenant_id, child_id=l2_id,
                                 parent_id=l3_id)

    # L2/L3 汇总报告正文：LLM 融合子簇摘要（小预算）；失败降级拼接
    llm = None
    for level, ids_map in (
        (2, {2000 + g: [1000 + i for i in range(k)
                        if int(mid_model.labels_[i]) == g]
             for g in range(mid_k)}),
        (3, {3000 + g: [2000 + m for m in range(mid_k)
                        if int(top_model.labels_[m]) == g]
             for g in range(top_k)}),
    ):
        for report_id, child_ids in ids_map.items():
            children_text = _collect_children_summaries(
                store, tenant_id, child_ids, level - 1)
            body = children_text
            try:
                if llm is None:
                    llm = _resolve_llm(db, tenant_id=tenant_id)
                body = _chat_text(
                    [{"role": "user", "content":
                      f"把以下 {level - 1} 级社区报告要点融合成一段 300 字以内的"
                      f"{'课程群' if level == 2 else '专业大类'}综述：\n{children_text[:4000]}"}],
                    api_base=llm.api_base, api_key=llm.api_key, model=llm.model)
            except Exception as exc:  # noqa: BLE001
                log.info("层级报告 LLM 融合降级拼接：%s", exc)
            title_prefix = "课程群报告" if level == 2 else "专业大类报告"
            store.upsert_report(
                tenant_id=tenant_id, report_id=report_id,
                title=f"{title_prefix} {report_id % 1000}",
                findings=body[:4000], weakness_gap="", level=level)

    return {"mid_communities": mid_k, "top_communities": top_k,
            "hierarchy_levels": 3}


def _collect_children_summaries(store, tenant_id: int, child_ids: list[int],
                                level: int) -> str:
    rows = store.list_reports(tenant_id=tenant_id, level=level, limit=200)
    by_report = {r["id"]: r for r in rows if r.get("id")}
    parts = []
    for child in child_ids:
        node = by_report.get(f"tenant{tenant_id}:report:{child}")
        if node and node.get("findings"):
            parts.append(f"- {node.get('title')}：{str(node['findings'])[:200]}")
    return "\n".join(parts) or "（暂无子报告）"


# ═══════════════════ 模块 3：增量分流与预警 ═══════════════════════════════


def route_new_texts(
    db, *, tenant_id: int, texts: list[str], vectors: Any,
    source_name: str = "",
) -> dict[str, Any]:
    """增量分流：>= 阈值归簇 + 异步摘要重写；< 阈值开新簇并预警。

    vectors: (N, D) 已 L2 归一或原始向量均可（内部再归一）。
    返回 {assigned: [{cluster_id, similarity}], new_clusters: [...], alerts}。
    """
    store = get_global_store()
    centroids = pipeline.load_centroids(tenant_id)
    if centroids is None:
        raise GlobalGraphError("聚类中心未初始化，请先执行全量冷启动构建")

    labels, best = pipeline.assign_clusters(vectors, centroids)
    threshold = settings.GLOBAL_KGRAPH_ASSIGN_THRESHOLD

    assigned: list[dict] = []
    novel_texts: list[str] = []
    novel_vectors: list[list[float]] = []
    for index, text in enumerate(texts):
        similarity = float(best[index])
        if similarity >= threshold:
            cluster_id = int(labels[index])
            _append_cluster_file(tenant_id, cluster_id, text)
            assigned.append({"cluster_id": cluster_id,
                             "similarity": round(similarity, 4)})
        else:
            novel_texts.append(text)
            novel_vectors.append(
                pipeline.l2_normalize(
                    np.asarray([vectors[index]], dtype=np.float32))[0].tolist())

    # 新型未知技能：开新簇 K+1...，扩展 centroids.npy，打预警标签
    new_clusters: list[dict] = []
    if novel_texts:
        current_k = centroids.shape[0]
        extra = np.asarray(novel_vectors, dtype=np.float32)
        expanded = pipeline.l2_normalize(np.vstack([centroids, extra]))
        np.save(pipeline.centroids_path(tenant_id), expanded.astype(np.float32))
        for offset, (text, vector) in enumerate(zip(novel_texts, extra)):
            cluster_id = current_k + offset
            path = pipeline.cluster_file_path(tenant_id, cluster_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            store.upsert_cluster(
                tenant_id=tenant_id, cluster_id=cluster_id,
                name=f"新兴技能簇 {cluster_id}",
                summary=f"【教研预警】来源「{source_name or '增量导入'}」的新模式："
                        f"与既有全部课程簇相似度低于 {threshold}，判定为未覆盖的"
                        f"产业新技能/未开设课程。\n\n{text[:500]}",
                document_count=1, centroid_vector=vector.tolist(),
                alert=ALERT_UNCOVERED)
            new_clusters.append({"cluster_id": cluster_id,
                                 "preview": text[:80]})
        log.warning("全局图谱教研预警：%d 个新型未知技能簇（来源=%s）",
                    len(novel_texts), source_name)

    # 归入既有簇的文本：异步触发受影响簇的摘要重写（不阻塞请求）
    touched = sorted({a["cluster_id"] for a in assigned})
    if touched:
        threading.Thread(
            target=_refresh_summaries_safely,
            args=(tenant_id, touched), daemon=True,
        ).start()

    alerts = store.list_alerts(tenant_id=tenant_id)
    return {"assigned": assigned, "new_clusters": new_clusters,
            "touched_clusters": touched,
            "alerts": [{"cluster_id": a.get("cluster_id"),
                        "summary": (a.get("summary") or "")[:200]}
                       for a in alerts]}


def _append_cluster_file(tenant_id: int, cluster_id: int, text: str) -> None:
    path = pipeline.cluster_file_path(tenant_id, cluster_id)
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.write_text((existing + "\n\n" + text).strip(), encoding="utf-8")
    # 追加即改变内容哈希 -> 下次 summarize 会自动重写该簇（无需额外登记）


def _refresh_summaries_safely(tenant_id: int, cluster_ids: list[int]) -> None:
    """后台线程：重写受影响簇的摘要（独立兜底，异常只记日志）。

    ⚠️ 必须自己开一个 DB 会话：调用方（`route_new_texts`）跑在请求里，它的 session
    在响应返回时就关了，后台线程拿不到。以前这里直接传 `None` 进去 —— 于是
    「解析 LLM 模型」这一步永远失败，每个被刷新的簇都被写上一句「摘要生成失败」，
    而且**静默**。现在传真会话，失败也按 ERROR 记出来。
    """
    from app.db.session import SessionLocal

    try:
        buckets = {cid: pipeline.cluster_content(tenant_id, cid).split("\n\n")
                   for cid in cluster_ids}
        buckets = {cid: [m for m in members if m.strip()]
                   for cid, members in buckets.items()}
        with SessionLocal() as db:  # type: ignore[call-arg]
            result = summarize_clusters(db, tenant_id=tenant_id, buckets=buckets)
        # 这里在后台线程里跑，没法把 errors 回给请求方；至少要按 ERROR 记出来，
        # 不能再「看起来成功、其实一条摘要都没生成」
        for item in result.get("errors") or []:
            log.error("增量摘要重写有失败项：tenant=%s %s", tenant_id, item)
    except Exception:  # noqa: BLE001 - LLM 缺失等：留待下次全量构建
        log.error("增量摘要重写失败（将随下次构建补齐）：tenant=%s clusters=%s",
                  tenant_id, cluster_ids, exc_info=True)
