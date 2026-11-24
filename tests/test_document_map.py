"""文档知识地图：章节分组、表格目录、文档简报。"""
from __future__ import annotations

import json
from types import SimpleNamespace

from app.services import document_map_service as dm


def chunk(index: int, section: str, content: str):
    return SimpleNamespace(
        chunk_index=index,
        section=section,
        content=content,
        media_type="document",
        content_kind="text",
    )


def test_heading_level():
    assert dm._heading_level("一、专业定位") == 1
    assert dm._heading_level("（一）培养目标") == 2
    assert dm._heading_level("1.课程设置") == 3


def test_build_sections_and_table_catalog():
    chunks = [
        chunk(0, "一、专业定位", "专业定位正文。"),
        chunk(1, "一、专业定位", "继续说明。"),
        chunk(
            2,
            "二、课程设置",
            "表：课程矩阵\n\n| 课程 | A1 |\n| --- | --- |\n| 数学 | H |\n| 英语 | M |",
        ),
    ]
    sections = dm._build_sections(chunks)
    assert [item["title"] for item in sections] == ["一、专业定位", "二、课程设置"]
    assert sections[0]["chunk_indexes"] == [0, 1]
    assert sections[0]["summary"]

    tables = dm._build_tables(chunks, sections)
    assert len(tables) == 1
    assert tables[0]["caption"] == "表：课程矩阵"
    assert tables[0]["row_count"] == 2
    assert tables[0]["section_id"] == sections[1]["id"]
    assert sections[1]["table_ids"] == [tables[0]["id"]]


def test_suggest_questions_follow_document_map():
    task = SimpleNamespace(filename="航空物流培养方案.docx", key_points_structured=[])
    map_row = SimpleNamespace(
        sections_json=json.dumps(
            [
                {"title": "文档信息", "summary": "封面", "chunk_count": 10},
                {"title": "二、培养目标", "summary": "培养目标摘要", "chunk_count": 4},
                {"title": "三、课程设置", "summary": "课程摘要", "chunk_count": 6},
            ],
            ensure_ascii=False,
        ),
        tables_json=json.dumps(
            [
                {"caption": "表：教学进程表", "row_count": 33},
                {"caption": "表：职业能力分析", "row_count": 10},
            ],
            ensure_ascii=False,
        ),
    )
    questions = dm.suggest_questions(task, map_row)
    assert questions[0] == "《航空物流培养方案》主要讲了什么？"
    assert questions[1] == "「三、课程设置」主要讲了什么？"
    assert questions[2] == "「表：教学进程表」这张表主要记录了什么？"


def test_suggest_questions_falls_back_without_map():
    task = SimpleNamespace(filename="说明.docx", key_points_structured=[])
    questions = dm.suggest_questions(task, None)
    assert questions
    assert questions[0] == "《说明》主要讲了什么？"


def test_build_brief_uses_existing_summary_and_key_points():
    task = SimpleNamespace(
        filename="培养方案.docx",
        summary="这是文档概览。",
        key_points_json='[{"topic":"培养目标","core_concept":"面向航空物流岗位"}]',
    )
    brief = dm._build_brief(
        task,
        [{"id": "s1", "title": "一、专业定位", "summary": "定位摘要"}],
        [{"id": "t1"}],
    )
    assert "培养方案.docx" in brief
    assert "这是文档概览。" in brief
    assert "培养目标：面向航空物流岗位" in brief
    assert "1 个章节，1 张表格" in brief
