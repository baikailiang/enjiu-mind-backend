"""文档知识地图：目录、章节摘要、表格目录、文档简报。

每份导入任务生成一份，供文档智能体工具读取。它不复制正文，只保存结构、
摘要和 chunk_index 映射；章节正文仍从 knowledge_chunks 按需读取。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.document_map import (
    MAP_STATUS_BUILDING,
    MAP_STATUS_FAILED,
    MAP_STATUS_READY,
    KnowledgeDocumentMap,
)
from app.models.import_task import KnowledgeImportTask
from app.models.knowledge_chunk import KnowledgeChunk

_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_HEADING_NUM_RE = re.compile(r"^(?:#+\s*)?([一二三四五六七八九十]+、|（[一二三四五六七八九十]+）|\d+[\.、]|（\d+）)")
_NOISE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|\[[^\]]*\]\([^)]*\)|[*_`>#]+")


class DocumentMapError(RuntimeError):
    pass


def _clean_text(text: str) -> str:
    text = _NOISE_RE.sub(" ", text or "")
    return re.sub(r"\s+", " ", text).strip()


def _summary_of(text: str, limit: int = 240) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned[:limit]
    for sep in ("。", "！", "？", "；", ". "):
        index = cut.rfind(sep)
        if index >= int(limit * 0.55):
            cut = cut[: index + len(sep)]
            break
    return cut.rstrip() + "…"


def _heading_level(title: str) -> int:
    match = _HEADING_NUM_RE.match(title.strip())
    if not match:
        return 2
    prefix = match.group(1)
    if re.match(r"^[一二三四五六七八九十]+、", prefix):
        return 1
    if prefix.startswith("（"):
        return 2
    return 3


def _table_block(text: str) -> Optional[tuple[str, list[str], int]]:
    """返回（表名、表头、数据行数）；不是 Markdown 表格返回 None。"""
    lines = text.splitlines()
    for index in range(len(lines) - 1):
        if not lines[index].lstrip().startswith("|"):
            continue
        if not _TABLE_SEPARATOR_RE.match(lines[index + 1]):
            continue
        end = index + 2
        while end < len(lines) and lines[end].lstrip().startswith("|"):
            end += 1
        caption = ""
        for prev in reversed(lines[:index]):
            candidate = _clean_text(prev)
            if candidate:
                caption = candidate[:160]
                break
        return caption, lines[index], max(0, end - index - 2)
    return None


def _build_sections(chunks: list[KnowledgeChunk]) -> list[dict[str, Any]]:
    groups: list[tuple[str, list[KnowledgeChunk]]] = []
    by_title: dict[str, list[KnowledgeChunk]] = {}
    order: list[str] = []
    for chunk in chunks:
        title = (chunk.section or "").strip() or "正文"
        if title not in by_title:
            by_title[title] = []
            order.append(title)
        by_title[title].append(chunk)

    # 没有标题、只有一个“正文”且分块很多时，按窗口切段，避免整篇只有一个摘要
    if order == ["正文"] and len(chunks) > 12:
        for start in range(0, len(chunks), 8):
            window = chunks[start : start + 8]
            title = _summary_of(window[0].content, 36) or f"内容段 {start // 8 + 1}"
            groups.append((title, window))
    else:
        groups = [(title, by_title[title]) for title in order]

    sections: list[dict[str, Any]] = []
    for index, (title, items) in enumerate(groups, start=1):
        text = "\n\n".join(item.content for item in items)
        sections.append(
            {
                "id": f"s{index}",
                "title": title,
                "level": _heading_level(title),
                "summary": _summary_of(text),
                "chunk_indexes": [item.chunk_index for item in items],
                "chunk_count": len(items),
                "table_ids": [],
            }
        )
    return sections


def _build_tables(
    chunks: list[KnowledgeChunk], sections: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    section_of_chunk: dict[int, str] = {}
    for section in sections:
        for index in section["chunk_indexes"]:
            section_of_chunk[index] = section["id"]
    tables: list[dict[str, Any]] = []
    for chunk in chunks:
        parsed = _table_block(chunk.content)
        if parsed is None:
            continue
        caption, header, row_count = parsed
        table_id = f"t{len(tables) + 1}"
        section_id = section_of_chunk.get(chunk.chunk_index, "")
        columns = max(0, header.count("|") - 1)
        tables.append(
            {
                "id": table_id,
                "section_id": section_id,
                "caption": caption or (chunk.section or "表格"),
                "header": header,
                "row_count": row_count,
                "column_count": columns,
                "summary": f"{row_count} 行 × {columns} 列",
                "chunk_index": chunk.chunk_index,
            }
        )
        for section in sections:
            if section["id"] == section_id:
                section["table_ids"].append(table_id)
                break
    return tables


def _build_brief(
    task: KnowledgeImportTask,
    sections: list[dict[str, Any]],
    tables: list[dict[str, Any]],
) -> str:
    parts: list[str] = [f"文档：{task.filename}"]
    summary = (task.summary or "").strip()
    if summary:
        parts.append(f"文档概览：{summary[:1600]}")
    key_points: list[Any] = []
    if getattr(task, "key_points_json", None):
        try:
            key_points = json.loads(task.key_points_json)
        except (TypeError, ValueError):
            key_points = []
    if isinstance(key_points, list) and key_points:
        lines = []
        for item in key_points[:8]:
            if isinstance(item, dict):
                topic = str(item.get("topic") or "").strip()
                concept = str(item.get("core_concept") or "").strip()
                if topic or concept:
                    lines.append(f"- {topic}：{concept}" if topic else f"- {concept}")
        if lines:
            parts.append("核心知识点：\n" + "\n".join(lines))
    parts.append(f"结构：{len(sections)} 个章节，{len(tables)} 张表格。")
    if not summary and sections:
        parts.append(
            "章节摘要：\n"
            + "\n".join(f"- {item['title']}：{item['summary']}" for item in sections[:12])
        )
    return "\n\n".join(parts)


def build_map(db: Session, task: KnowledgeImportTask) -> KnowledgeDocumentMap:
    """生成或重建一份文档地图；失败时写 failed 状态后抛出。"""
    row = db.scalar(
        select(KnowledgeDocumentMap).where(
            KnowledgeDocumentMap.task_id == task.task_id
        )
    )
    if row is None:
        row = KnowledgeDocumentMap(
            tenant_id=task.tenant_id,
            kb_id=task.kb_id,
            task_id=task.task_id,
            status=MAP_STATUS_BUILDING,
        )
        db.add(row)
    else:
        row.status = MAP_STATUS_BUILDING
        row.error_message = None
    db.commit()

    try:
        chunks = list(
            db.scalars(
                select(KnowledgeChunk)
                .where(
                    KnowledgeChunk.task_id == task.task_id,
                    KnowledgeChunk.enabled.is_(True),
                )
                .order_by(KnowledgeChunk.chunk_index.asc())
            ).all()
        )
        if not chunks:
            raise DocumentMapError("没有可用于生成地图的分块")

        sections = _build_sections(chunks)
        tables = _build_tables(chunks, sections)
        brief = _build_brief(task, sections, tables)

        row.brief = brief
        row.outline_json = json.dumps(sections, ensure_ascii=False)
        row.sections_json = json.dumps(sections, ensure_ascii=False)
        row.tables_json = json.dumps(tables, ensure_ascii=False)
        row.status = MAP_STATUS_READY
        row.version = str(getattr(task, "parser_version", None) or "v1")
        row.error_message = None
        db.commit()
        db.refresh(row)
        return row
    except Exception as exc:  # noqa: BLE001 - 地图失败不能影响导入成功状态
        row.status = MAP_STATUS_FAILED
        row.error_message = str(exc)[:500] or "生成失败"
        db.commit()
        raise DocumentMapError(row.error_message) from exc


def suggest_questions(
    task: Any, map_row: Optional[KnowledgeDocumentMap], limit: int = 3
) -> list[str]:
    """按文档地图生成推荐问题，避免所有文档看到同一组固定文案。"""
    filename = str(getattr(task, "filename", "") or "这份文档")
    title = Path(filename).stem or filename
    questions = [f"《{title}》主要讲了什么？"]

    sections = load_json(map_row.sections_json) if map_row is not None else []
    tables = load_json(map_row.tables_json) if map_row is not None else []

    # 优先选正文体量最大的章节；跳过封面/文档信息这类没有主题的标题
    candidates = [
        item for item in sections
        if item.get("title") and str(item.get("title")) not in {"文档信息", "封面"}
    ]
    candidates.sort(
        key=lambda item: (
            int(item.get("chunk_count") or 0),
            len(str(item.get("summary") or "")),
        ),
        reverse=True,
    )
    if candidates:
        questions.append(f"「{candidates[0]['title']}」主要讲了什么？")

    table_candidates = [item for item in tables if item.get("caption")]
    table_candidates.sort(
        key=lambda item: int(item.get("row_count") or 0), reverse=True
    )
    if table_candidates:
        caption = str(table_candidates[0]["caption"]).strip()
        if len(caption) > 48:
            caption = caption[:48] + "…"
        questions.append(f"「{caption}」这张表主要记录了什么？")

    # 地图暂时没有章节/表格时，用核心知识点补足
    key_points = getattr(task, "key_points_structured", None) or []
    for item in key_points:
        if not isinstance(item, dict):
            continue
        topic = str(item.get("topic") or "").strip()
        if topic:
            question = f"关于「{topic}」，文档是怎么说的？"
            if question not in questions:
                questions.append(question)
        if len(questions) >= limit:
            break

    if len(questions) < limit:
        questions.append("文档包含哪些章节和表格？")
    return questions[:limit]


def get_map(db: Session, task_id: str) -> Optional[KnowledgeDocumentMap]:
    return db.scalar(
        select(KnowledgeDocumentMap).where(KnowledgeDocumentMap.task_id == task_id)
    )


def delete_map(db: Session, task_id: str) -> None:
    row = get_map(db, task_id)
    if row is not None:
        db.delete(row)
        db.commit()


def load_json(raw: Optional[str]) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []
