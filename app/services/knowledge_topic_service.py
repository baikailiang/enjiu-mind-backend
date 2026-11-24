"""智能专题：文档画像、聚类、命名与人工调整。

设计口径：
- 专题与手动目录正交，目录仍由用户维护；
- 一份文档只保留一个主专题，低置信度进入「未归类」；
- 增量整理只处理未归属文档；重建只重算非人工归属的文档；
- 人工改名/移动不会被自动整理覆盖；
- 任何失败只影响专题视图，不影响导入、检索与问答。
"""
from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.import_task import (
    IMPORT_STATUS_SUCCESS,
    KnowledgeImportTask,
    TASK_TYPE_REINDEX,
)
from app.models.knowledge import KnowledgeBase
from app.models.knowledge_topic import (
    TOPIC_JOB_MODE_INCREMENTAL,
    TOPIC_JOB_MODE_REBUILD,
    TOPIC_SOURCE_AUTO,
    TOPIC_SOURCE_MANUAL,
    TOPIC_STATUS_ACTIVE,
    TOPIC_STATUS_HIDDEN,
    KnowledgeTopic,
    KnowledgeTopicDocument,
    KnowledgeTopicJob,
)
from app.services import document_map_service

log = logging.getLogger(__name__)

_MAX_NAME_CHARS = 24
_MAX_KEYWORDS = 6
_MAX_REPRESENTATIVES = 6
_REPRESENTATIVE_CHARS = 320


# ── 向量工具 ────────────────────────────────────────────────────────────────


def _normalize(vector: Iterable[float]) -> list[float]:
    values = [float(v) for v in vector]
    norm = math.sqrt(sum(v * v for v in values))
    if norm <= 1e-12:
        return values
    return [v / norm for v in values]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return float(sum(x * y for x, y in zip(a, b)))


def _centroid(vectors: list[list[float]]) -> list[float]:
    if not vectors:
        return []
    size = len(vectors[0])
    total = [0.0] * size
    for vector in vectors:
        for index, value in enumerate(vector[:size]):
            total[index] += value
    return _normalize(total)


def _loads_list(raw: Optional[str]) -> list[Any]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _topic_centroid(topic: KnowledgeTopic) -> list[float]:
    raw = _loads_list(topic.centroid_json)
    return [float(item) for item in raw if isinstance(item, (int, float))]


# ── 文档画像 ────────────────────────────────────────────────────────────────


def _task_keywords(task: KnowledgeImportTask) -> list[str]:
    keywords: list[str] = []
    try:
        points = task.key_points_structured
    except Exception:  # noqa: BLE001 - 脏数据按无知识点处理
        points = []
    for point in points[:5]:
        if isinstance(point, dict):
            topic = str(point.get("topic") or "").strip()
            if topic:
                keywords.append(topic)
        elif isinstance(point, str) and point.strip():
            keywords.append(point.strip())
    return keywords


def build_document_profile(db: Session, task: KnowledgeImportTask) -> str:
    """拼出送去向量化的文档画像；不读全文，只用标题/概览/知识点/地图。"""
    parts: list[str] = [task.filename or ""]
    if task.summary:
        parts.append(str(task.summary))
    points = _task_keywords(task)
    if points:
        parts.append("核心知识点：" + "；".join(points))
    map_row = document_map_service.get_map(db, task.task_id)
    if map_row is not None:
        if map_row.brief:
            parts.append(str(map_row.brief))
        outline = document_map_service.load_json(map_row.outline_json)
        titles = [
            str(item.get("title") or "").strip()
            for item in outline[:10]
            if isinstance(item, dict)
        ]
        titles = [title for title in titles if title]
        if titles:
            parts.append("章节目录：" + "；".join(titles))
    profile = "\n".join(part for part in parts if part).strip()
    limit = max(200, int(settings.TOPIC_PROFILE_MAX_CHARS or 1600))
    return profile[:limit]


def _resolve_embedding_config(db: Session, kb_id: int) -> Any:
    from app.services.rag_chat_service import resolve_kb_embedding

    config = resolve_kb_embedding(db, kb_id)
    if config is None:
        raise RuntimeError("知识库没有可用的向量模型，无法整理专题")
    return config


def embed_tasks(
    db: Session, kb_id: int, tasks: list[KnowledgeImportTask]
) -> dict[str, list[float]]:
    """批量生成文档画像向量；顺序与 tasks 一致。"""
    if not tasks:
        return {}
    from app.services import embedding_router

    config = _resolve_embedding_config(db, kb_id)
    texts = [build_document_profile(db, task) for task in tasks]
    vectors = embedding_router.embed_texts(texts, config)
    return {
        task.task_id: _normalize(vector)
        for task, vector in zip(tasks, vectors)
        if vector
    }


# ── 聚类 ────────────────────────────────────────────────────────────────────


def _agglomerative(
    vectors: list[list[float]], threshold: float
) -> list[list[int]]:
    """余弦距离层次聚类；返回每个簇的下标列表。"""
    from sklearn.cluster import AgglomerativeClustering

    if len(vectors) < 2:
        return [[0]] if vectors else []
    model = AgglomerativeClustering(
        n_clusters=None,
        metric="cosine",
        linkage="average",
        distance_threshold=max(0.0, 1.0 - threshold),
    )
    labels = model.fit_predict(vectors)
    groups: dict[int, list[int]] = {}
    for index, label in enumerate(labels):
        groups.setdefault(int(label), []).append(index)
    return list(groups.values())


def _greedy_clusters(
    vectors: list[list[float]], threshold: float
) -> list[list[int]]:
    """无 sklearn 时的兜底：逐篇归入最近的簇中心，否则新建簇。"""
    clusters: list[dict[str, Any]] = []
    for index, vector in enumerate(vectors):
        best_index = -1
        best_score = -1.0
        for pos, cluster in enumerate(clusters):
            score = _cosine(vector, cluster["centroid"])
            if score > best_score:
                best_score = score
                best_index = pos
        if best_index >= 0 and best_score >= threshold:
            cluster = clusters[best_index]
            cluster["members"].append(index)
            cluster["centroid"] = _centroid([vectors[i] for i in cluster["members"]])
        else:
            clusters.append({"members": [index], "centroid": vector})
    return [cluster["members"] for cluster in clusters]


def cluster_vectors(
    vectors: list[list[float]], *, threshold: float
) -> list[list[int]]:
    try:
        return _agglomerative(vectors, threshold)
    except Exception:  # noqa: BLE001 - 依赖/数值异常时退回贪心
        log.warning("层次聚类失败，改用贪心聚类", exc_info=True)
        return _greedy_clusters(vectors, threshold)


# ── 命名 ────────────────────────────────────────────────────────────────────


def _clean_name(raw: str, fallback: str) -> str:
    name = re.sub(r"\s+", " ", str(raw or "")).strip().strip("《》\"'“”")
    name = re.sub(r"[，。；、,.!?！？:：]+$", "", name)
    if not name:
        return fallback
    return name[:_MAX_NAME_CHARS]


def _fallback_name(tasks: list[KnowledgeImportTask]) -> str:
    for task in tasks:
        keywords = _task_keywords(task)
        if keywords:
            return _clean_name(keywords[0], "未命名专题")
    for task in tasks:
        stem = Path(task.filename or "").stem.strip()
        if stem:
            return _clean_name(stem, "未命名专题")
    return "未命名专题"


def _fallback_keywords(tasks: list[KnowledgeImportTask]) -> list[str]:
    counter: Counter[str] = Counter()
    for task in tasks:
        counter.update(_task_keywords(task))
    return [word for word, _ in counter.most_common(_MAX_KEYWORDS)]


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start : end + 1])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def name_topic(
    db: Session,
    *,
    tasks: list[KnowledgeImportTask],
    tenant_id: Optional[int],
    used_names: set[str],
) -> tuple[str, list[str]]:
    """让大模型给一个簇起名；失败回退到知识点/文件名。"""
    fallback = _fallback_name(tasks)
    keywords = _fallback_keywords(tasks)
    name = fallback
    try:
        from app.services.rag_chat_service import resolve_chat_llm
        from app.services.summary_service import chat_text

        llm = resolve_chat_llm(db, tenant_id=tenant_id)
        lines: list[str] = []
        for task in tasks[:_MAX_REPRESENTATIVES]:
            profile = " ".join(
                part
                for part in [
                    task.filename or "",
                    str(task.summary or "")[:_REPRESENTATIVE_CHARS],
                ]
                if part
            )
            lines.append(f"- {profile[: _REPRESENTATIVE_CHARS + 80]}")
        prompt = (
            "你是知识库内容策展人。下面是一组内容相关的文档，请为它们归纳一个专题名。\n"
            "只输出 JSON，不要解释：\n"
            '{"name":"2-12个字的专题名","keywords":["关键词1","关键词2","关键词3"]}\n'
            "要求：名称具体、短、不要「其他/综合/文档合集/未分类」这类空泛词；"
            "关键词 3-5 个，来自文档内容。\n\n文档：\n" + "\n".join(lines)
        )
        raw = chat_text(
            [
                {
                    "role": "system",
                    "content": "你只输出一个 JSON 对象，不要 Markdown 代码块。",
                },
                {"role": "user", "content": prompt},
            ],
            api_base=llm.api_base,
            api_key=llm.api_key,
            model=llm.model,
        )
        payload = _parse_json_object(raw)
        name = _clean_name(str(payload.get("name") or ""), fallback)
        raw_keywords = payload.get("keywords")
        if isinstance(raw_keywords, list):
            keywords = [
                str(item).strip()
                for item in raw_keywords[:_MAX_KEYWORDS]
                if str(item).strip()
            ] or keywords
    except Exception:  # noqa: BLE001 - 命名失败不影响聚类
        log.info("专题自动命名失败，使用兜底名称", exc_info=True)

    unique = name
    suffix = 2
    while unique in used_names:
        unique = f"{name}（{suffix}）"
        suffix += 1
    used_names.add(unique)
    return unique, keywords[:_MAX_KEYWORDS]


# ── 整理主流程 ──────────────────────────────────────────────────────────────


def _load_success_tasks(db: Session, kb_id: int) -> list[KnowledgeImportTask]:
    return list(
        db.scalars(
            select(KnowledgeImportTask)
            .where(
                KnowledgeImportTask.kb_id == kb_id,
                KnowledgeImportTask.status == IMPORT_STATUS_SUCCESS,
                KnowledgeImportTask.task_type.notin_(
                    (TASK_TYPE_REINDEX, "url_source")
                ),
                KnowledgeImportTask.filename != "",
            )
            .order_by(KnowledgeImportTask.id.asc())
        ).all()
    )


def _active_topics(db: Session, kb_id: int) -> list[KnowledgeTopic]:
    return list(
        db.scalars(
            select(KnowledgeTopic)
            .where(
                KnowledgeTopic.kb_id == kb_id,
                KnowledgeTopic.status == TOPIC_STATUS_ACTIVE,
            )
            .order_by(KnowledgeTopic.id.asc())
        ).all()
    )


def _mapping_rows(db: Session, kb_id: int) -> dict[str, KnowledgeTopicDocument]:
    rows = db.scalars(
        select(KnowledgeTopicDocument).where(KnowledgeTopicDocument.kb_id == kb_id)
    ).all()
    return {row.task_id: row for row in rows}


def _topic_by_id(topics: list[KnowledgeTopic]) -> dict[int, KnowledgeTopic]:
    return {topic.id: topic for topic in topics}


def _update_topic_meta(
    topic: KnowledgeTopic,
    member_ids: list[str],
    vectors: dict[str, list[float]],
    tasks_by_id: dict[str, KnowledgeImportTask],
) -> None:
    topic.doc_count = len(member_ids)
    vectors_for_topic = [vectors[task_id] for task_id in member_ids if task_id in vectors]
    if vectors_for_topic:
        topic.centroid_json = json.dumps(_centroid(vectors_for_topic))
    # 没有向量时保留旧中心（人工移动/合并不应为了重算中心再调一次向量服务）
    ordered = [
        tasks_by_id[task_id]
        for task_id in member_ids
        if task_id in tasks_by_id
    ]
    ordered.sort(key=lambda task: task.updated_at or task.created_at, reverse=True)
    topic.cover_task_id = ordered[0].task_id if ordered else None
    topic.updated_at = datetime.now()


def _create_topic(
    db: Session,
    *,
    kb: KnowledgeBase,
    name: str,
    keywords: list[str],
    member_ids: list[str],
    vectors: dict[str, list[float]],
    tasks_by_id: dict[str, KnowledgeImportTask],
) -> KnowledgeTopic:
    topic = KnowledgeTopic(
        tenant_id=kb.tenant_id,
        kb_id=kb.id,
        name=name,
        description="",
        keywords_json=json.dumps(keywords, ensure_ascii=False),
        source=TOPIC_SOURCE_AUTO,
        centroid_json="[]",
        doc_count=0,
        status=TOPIC_STATUS_ACTIVE,
    )
    db.add(topic)
    db.flush()  # 拿到 topic.id 再写归属
    _update_topic_meta(topic, member_ids, vectors, tasks_by_id)
    return topic


def _assign(
    db: Session,
    *,
    kb_id: int,
    tenant_id: Optional[int],
    task_id: str,
    topic_id: Optional[int],
    score: float,
    source: str,
    mappings: dict[str, KnowledgeTopicDocument],
) -> None:
    row = mappings.get(task_id)
    if topic_id is None:
        if row is not None and row.source != TOPIC_SOURCE_MANUAL:
            db.delete(row)
            mappings.pop(task_id, None)
        return
    if row is None:
        row = KnowledgeTopicDocument(
            tenant_id=tenant_id,
            kb_id=kb_id,
            topic_id=topic_id,
            task_id=task_id,
            score=score,
            source=source,
        )
        db.add(row)
        mappings[task_id] = row
        return
    row.topic_id = topic_id
    row.score = score
    row.source = source


def _delete_empty_topics(
    db: Session, topics: Iterable[KnowledgeTopic], member_counts: dict[int, int]
) -> None:
    for topic in topics:
        count = member_counts.get(topic.id, 0)
        if count > 0:
            continue
        if topic.name_locked:
            topic.status = TOPIC_STATUS_HIDDEN
            topic.doc_count = 0
            continue
        db.delete(topic)


def run_organize(
    db: Session,
    *,
    kb_id: int,
    mode: str = TOPIC_JOB_MODE_INCREMENTAL,
    job: Optional[KnowledgeTopicJob] = None,
) -> dict[str, int]:
    """执行一次专题整理；返回统计信息。调用方负责 job 状态与事务提交。"""
    if not settings.TOPIC_ENABLED:
        return {"topics": 0, "assigned": 0, "unassigned": 0, "skipped": 1}
    kb = db.get(KnowledgeBase, kb_id)
    if kb is None:
        raise RuntimeError("知识库不存在")

    tasks = _load_success_tasks(db, kb_id)
    if job is not None:
        job.total = len(tasks)
        job.processed = 0
        job.progress = 5
        db.commit()

    if not tasks:
        _delete_empty_topics(db, _active_topics(db, kb_id), {})
        db.commit()
        return {"topics": 0, "assigned": 0, "unassigned": 0, "skipped": 0}

    vectors = embed_tasks(db, kb_id, tasks)
    if job is not None:
        job.progress = 35
        job.processed = len(vectors)
        db.commit()
    if not vectors:
        raise RuntimeError("没有生成任何文档向量，无法整理专题")

    tasks_by_id = {task.task_id: task for task in tasks}
    mappings = _mapping_rows(db, kb_id)
    topics = _active_topics(db, kb_id)
    topics_by_id = _topic_by_id(topics)

    # 先算一轮现有专题中心（兼容历史/被人工调整过的主题）
    member_vectors: dict[int, list[list[float]]] = {topic.id: [] for topic in topics}
    for task_id, row in mappings.items():
        if row.topic_id in member_vectors and task_id in vectors:
            member_vectors[row.topic_id].append(vectors[task_id])
    for topic in topics:
        if member_vectors.get(topic.id):
            topic.centroid_json = json.dumps(_centroid(member_vectors[topic.id]))
    db.flush()

    assignments: dict[str, tuple[Optional[int], float]] = {}
    pending: list[KnowledgeImportTask] = []
    rebuild = mode == TOPIC_JOB_MODE_REBUILD

    for task in tasks:
        task_id = task.task_id
        vector = vectors.get(task_id)
        if vector is None:
            continue
        existing = mappings.get(task_id)
        # 人工归属始终保留
        if existing is not None and existing.source == TOPIC_SOURCE_MANUAL:
            assignments[task_id] = (existing.topic_id, existing.score or 1.0)
            continue
        # 增量模式：已自动归属且专题仍有效，保持不动
        if (
            not rebuild
            and existing is not None
            and existing.topic_id in topics_by_id
        ):
            assignments[task_id] = (existing.topic_id, existing.score or 0.0)
            continue
        best_topic: Optional[KnowledgeTopic] = None
        best_score = -1.0
        for topic in topics:
            centroid = _topic_centroid(topic)
            score = _cosine(vector, centroid)
            if score > best_score:
                best_score = score
                best_topic = topic
        if (
            best_topic is not None
            and best_score >= settings.TOPIC_SIMILARITY_THRESHOLD
        ):
            assignments[task_id] = (best_topic.id, best_score)
        else:
            pending.append(task)

    if job is not None:
        job.progress = 55
        db.commit()

    # 剩下的文档彼此聚类，形成新专题
    used_names = {
        topic.name
        for topic in db.scalars(
            select(KnowledgeTopic).where(KnowledgeTopic.kb_id == kb_id)
        ).all()
    }
    if pending:
        pending_vectors = [vectors[task.task_id] for task in pending]
        groups = cluster_vectors(
            pending_vectors,
            threshold=settings.TOPIC_SIMILARITY_THRESHOLD,
        )
        # 大簇优先；受专题数量上限约束
        groups.sort(key=len, reverse=True)
        slots = max(0, int(settings.TOPIC_MAX_TOPICS) - len(topics))
        created = 0
        for group in groups:
            member_tasks = [pending[index] for index in group]
            if len(member_tasks) < max(2, int(settings.TOPIC_MIN_DOCS or 2)):
                continue
            if created >= slots:
                continue
            member_ids = [task.task_id for task in member_tasks]
            name, keywords = name_topic(
                db,
                tasks=member_tasks,
                tenant_id=kb.tenant_id,
                used_names=used_names,
            )
            topic = _create_topic(
                db,
                kb=kb,
                name=name,
                keywords=keywords,
                member_ids=member_ids,
                vectors=vectors,
                tasks_by_id=tasks_by_id,
            )
            topics.append(topic)
            topics_by_id[topic.id] = topic
            for task_id in member_ids:
                assignments[task_id] = (topic.id, 1.0)
            created += 1

    # 应用归属：非人工文档按新结果写回；人工文档不动
    for task in tasks:
        task_id = task.task_id
        existing = mappings.get(task_id)
        if existing is not None and existing.source == TOPIC_SOURCE_MANUAL:
            continue
        topic_id, score = assignments.get(task_id, (None, 0.0))
        _assign(
            db,
            kb_id=kb_id,
            tenant_id=kb.tenant_id,
            task_id=task_id,
            topic_id=topic_id,
            score=score,
            source=TOPIC_SOURCE_AUTO,
            mappings=mappings,
        )

    # 清理已删除文档的孤儿归属
    valid_ids = set(tasks_by_id)
    for task_id, row in list(mappings.items()):
        if task_id not in valid_ids:
            db.delete(row)
            mappings.pop(task_id, None)

    db.flush()

    # 重算每个专题的成员/中心/封面
    members: dict[int, list[str]] = {}
    for task_id, row in mappings.items():
        members.setdefault(row.topic_id, []).append(task_id)
    for topic in topics:
        member_ids = members.get(topic.id, [])
        _update_topic_meta(topic, member_ids, vectors, tasks_by_id)
    _delete_empty_topics(db, topics, {topic.id: len(members.get(topic.id, [])) for topic in topics})

    if job is not None:
        job.progress = 90
        job.processed = len(tasks)
        db.commit()

    assigned = sum(1 for row in mappings.values() if row.topic_id in topics_by_id)
    unassigned = len(tasks) - assigned
    db.commit()
    log.info(
        "专题整理完成：kb_id=%s mode=%s docs=%s topics=%s assigned=%s unassigned=%s",
        kb_id,
        mode,
        len(tasks),
        len(topics),
        assigned,
        unassigned,
    )
    return {
        "topics": len(topics),
        "assigned": assigned,
        "unassigned": unassigned,
        "skipped": 0,
    }


def topic_payload(topic: KnowledgeTopic) -> dict[str, Any]:
    return {
        "id": topic.id,
        "name": topic.name,
        "description": topic.description or "",
        "keywords": [
            str(item)
            for item in _loads_list(topic.keywords_json)
            if str(item).strip()
        ],
        "doc_count": topic.doc_count,
        "source": topic.source,
        "name_locked": bool(topic.name_locked),
        "cover_task_id": topic.cover_task_id,
        "updated_at": topic.updated_at,
    }


def job_payload(job: KnowledgeTopicJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "batch_id": job.batch_id,
        "mode": job.mode,
        "status": job.status,
        "progress": job.progress,
        "total": job.total,
        "processed": job.processed,
        "error_message": job.error_message,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
    }


def enqueue_batch(kb_id: int, batch_id: str) -> bool:
    """批次完成后投递增量整理；同一批次只投一次，投递失败不影响导入。"""
    if not settings.TOPIC_ENABLED:
        return False
    key = f"enjiu:topic-enqueued:{batch_id}"
    client = None
    reserved = True
    try:
        import redis

        client = redis.Redis.from_url(settings.CELERY_BROKER, decode_responses=True)
        reserved = bool(client.set(key, "1", nx=True, ex=86400))
        if not reserved:
            return False
    except Exception:  # noqa: BLE001 - Redis 不可用时不去重，任务锁仍会兜底
        log.warning("专题投递去重不可用，继续投递：batch_id=%s", batch_id)
    try:
        from app.tasks.topic_tasks import organize_topics_task

        organize_topics_task.apply_async(
            args=[kb_id, batch_id, TOPIC_JOB_MODE_INCREMENTAL],
            countdown=max(0, int(settings.TOPIC_JOB_DELAY_SECONDS or 0)),
        )
        return True
    except Exception:  # noqa: BLE001 - 专题失败不能影响导入
        if reserved and client is not None:
            try:
                client.delete(key)
            except Exception:  # noqa: BLE001
                pass
        log.warning("专题整理任务投递失败：kb_id=%s batch_id=%s", kb_id, batch_id, exc_info=True)
        return False
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def _topic_member_tasks(
    db: Session, topic_id: int
) -> list[KnowledgeImportTask]:
    task_ids = list(
        db.scalars(
            select(KnowledgeTopicDocument.task_id).where(
                KnowledgeTopicDocument.topic_id == topic_id
            )
        ).all()
    )
    if not task_ids:
        return []
    return list(
        db.scalars(
            select(KnowledgeImportTask).where(
                KnowledgeImportTask.task_id.in_(task_ids)
            )
        ).all()
    )


def recompute_topic_meta(db: Session, topic: KnowledgeTopic) -> None:
    """人工移动/合并后重算成员数与封面；中心留到下一次整理重算。"""
    tasks = _topic_member_tasks(db, topic.id)
    tasks_by_id = {task.task_id: task for task in tasks}
    _update_topic_meta(
        topic,
        [task.task_id for task in tasks],
        {},
        tasks_by_id,
    )


def assign_document(
    db: Session, *, kb_id: int, task_id: str, topic_id: Optional[int]
) -> None:
    """人工移动文档到专题；topic_id=None 表示移出专题（未归类）。"""
    task = db.scalar(
        select(KnowledgeImportTask).where(
            KnowledgeImportTask.task_id == task_id,
            KnowledgeImportTask.kb_id == kb_id,
        )
    )
    if task is None:
        raise ValueError("文档不存在")
    if task.status != IMPORT_STATUS_SUCCESS:
        raise ValueError("文档尚未导入完成")
    row = db.scalar(
        select(KnowledgeTopicDocument).where(
            KnowledgeTopicDocument.task_id == task_id
        )
    )
    old_topic_id = row.topic_id if row is not None else None
    if topic_id is None:
        if row is not None:
            db.delete(row)
            db.flush()
    else:
        topic = db.get(KnowledgeTopic, topic_id)
        if topic is None or topic.kb_id != kb_id:
            raise ValueError("专题不存在")
        if row is None:
            row = KnowledgeTopicDocument(
                tenant_id=task.tenant_id,
                kb_id=kb_id,
                topic_id=topic_id,
                task_id=task_id,
                score=1.0,
                source=TOPIC_SOURCE_MANUAL,
            )
            db.add(row)
        else:
            row.topic_id = topic_id
            row.score = 1.0
            row.source = TOPIC_SOURCE_MANUAL
        db.flush()
    if old_topic_id is not None:
        old_topic = db.get(KnowledgeTopic, old_topic_id)
        if old_topic is not None:
            recompute_topic_meta(db, old_topic)
    if topic_id is not None:
        topic = db.get(KnowledgeTopic, topic_id)
        if topic is not None:
            recompute_topic_meta(db, topic)


def merge_topics(
    db: Session, *, kb_id: int, topic_ids: list[int], name: Optional[str] = None
) -> KnowledgeTopic:
    """把多个专题合并到成员最多的那个；保留人工命名优先级。"""
    unique_ids = list(dict.fromkeys(int(item) for item in topic_ids))
    if len(unique_ids) < 2:
        raise ValueError("至少选择两个专题")
    topics = list(
        db.scalars(
            select(KnowledgeTopic).where(
                KnowledgeTopic.kb_id == kb_id,
                KnowledgeTopic.id.in_(unique_ids),
            )
        ).all()
    )
    if len(topics) != len(unique_ids):
        raise ValueError("专题不存在")
    topics.sort(key=lambda topic: topic.doc_count, reverse=True)
    target = topics[0]
    for source in topics[1:]:
        for row in db.scalars(
            select(KnowledgeTopicDocument).where(
                KnowledgeTopicDocument.topic_id == source.id
            )
        ).all():
            row.topic_id = target.id
        db.delete(source)
    if name and name.strip():
        target.name = name.strip()[:64]
        target.name_locked = True
    db.flush()
    recompute_topic_meta(db, target)
    return target
