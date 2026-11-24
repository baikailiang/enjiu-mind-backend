"""文档切分：自动/语义/结构三种策略与表格专用切分。"""
import zlib
import re

import pytest

from app.core.config import settings
from app.services import text_chunker as tc


def _bag_embedder(dim=64):
    """离线假向量：按相邻二元字组哈希，话题切换处会出现相似度低谷。"""

    def embed(texts):
        vectors = []
        for text in texts:
            vector = [0.0] * dim
            chars = re.sub(r"\s+", "", text)
            for index in range(len(chars) - 1):
                vector[zlib.crc32(chars[index : index + 2].encode()) % dim] += 1.0
            vectors.append(vector)
        return vectors

    return embed


def _chunks(doc: str, **kwargs):
    options = tc.ChunkOptions(**kwargs)
    return tc.chunk_markdown(doc, options)


def _plan(doc: str, embedder=None, **kwargs):
    options = tc.ChunkOptions(**kwargs)
    return tc.plan_chunks(doc, options, embedder=embedder)


# ── 标题提升与噪声 ───────────────────────────────────────────────────────────


def test_numbered_bold_subheads_stay_in_parent_section():
    """小节标题只作为优先断点，不再把同一章拆成一堆短块。"""
    doc = (
        "## 六、课程设置及要求\n\n"
        "**（一）课程体系结构图**\n\n"
        "这里是课程体系说明。\n\n"
        "**1.公共基础课程**\n\n"
        "公共基础课程包括数学、英语等。\n\n"
        "**1.1 课程目标**\n\n"
        "课程目标分为知识、能力、素质三类。\n"
    )
    chunks = _chunks(doc, strategy=tc.STRATEGY_STRUCTURE, max_chars=512)
    assert len(chunks) == 1
    assert chunks[0].section == "六、课程设置及要求"
    assert "（一）课程体系结构图" in chunks[0].text
    assert "1.公共基础课程" in chunks[0].text
    assert "1.1 课程目标" in chunks[0].text


def test_inline_bold_subheads_become_soft_boundaries():
    """`**（二）…** 在充分调研…` 要拆出标题，但不能强制断块。"""
    doc = (
        "## 二、编制过程\n\n"
        "总述。\n\n"
        "**（一）前期调研阶段**\n\n第一阶段正文。\n\n"
        "**（二）专业论证阶段** 第二阶段正文。\n\n"
        "**（三）初稿撰写阶段** 第三阶段正文。\n"
    )
    chunks = _chunks(doc, strategy=tc.STRATEGY_STRUCTURE, max_chars=512)
    assert len(chunks) == 1
    assert chunks[0].section == "二、编制过程"
    assert "**（二）专业论证阶段**" in chunks[0].text
    assert "第二阶段正文" in chunks[0].text


@pytest.mark.parametrize(
    "line, level",
    [
        ("一、专业名称及代码", 2),
        ("（一）课程体系结构图", 3),
        ("1.公共基础课程", 3),
        ("1.1 课程目标", 4),
        ("**（二）专业论证阶段**", 3),
    ],
)
def test_promote_heading_levels(line, level):
    promoted = tc._promote_heading(line)
    assert promoted is not None
    assert promoted[0] == level


def test_bold_toc_entries_are_noise_not_headings():
    doc = (
        "## 目录\n\n"
        "**（一）职业面向\t1**\n"
        "**（二）职业能力分析及要求\t1**\n\n"
        "航空物流管理专业正文。\n"
    )
    plan = _plan(doc, strategy=tc.STRATEGY_STRUCTURE)
    assert plan.quality.profile.heading_count == 1  # 只有「## 目录」
    assert plan.quality.profile.noise_chars > 0
    text = "\n".join(chunk.text for chunk in plan.chunks)
    assert "职业能力分析及要求\t1" not in text


def test_toc_lines_are_excluded_from_index():
    doc = (
        "## 一、专业名称及代码\n\n"
        "一、专业名称及代码\t1\n"
        "二、入学要求\t1\n"
        "三、修业年限\t1\n\n"
        "航空物流管理专业，专业代码 530803。\n"
    )
    plan = _plan(doc, strategy=tc.STRATEGY_STRUCTURE)
    text = "\n".join(chunk.text for chunk in plan.chunks)
    assert "入学要求\t1" not in text
    assert plan.quality.profile.noise_chars > 0


# ── 表格切分 ─────────────────────────────────────────────────────────────────


def test_table_chunks_repeat_compact_header():
    rows = "\n".join(f"| 课程{index} | {index} | 必修 |" for index in range(1, 40))
    doc = (
        "## 课程设置\n\n"
        "| 课程名称         | 学分   | 课程性质   |\n"
        "|------------------|--------|------------|\n"
        f"{rows}\n"
    )
    plan = _plan(
        doc,
        strategy=tc.STRATEGY_STRUCTURE,
        max_chars=120,
        table_max_chars=220,
    )
    table_chunks = [chunk for chunk in plan.chunks if chunk.kind == "table"]
    assert len(table_chunks) > 1
    for chunk in table_chunks:
        lines = [line for line in chunk.text.splitlines() if line.strip()]
        header_index = next(
            index for index, line in enumerate(lines) if line.startswith("| 课程名称 |")
        )
        assert tc._is_table_separator(lines[header_index + 1])
        assert len(chunk.text) <= 220
        assert chunk.header_complete is True
    assert plan.quality.header_complete_ratio == 1.0


def test_front_matter_is_replaced_by_metadata_chunk():
    doc = (
        "航空物流管理专业人才培养方案\n\n"
        "| 制（修）订人 | 张三 |\n"
        "| --- | --- |\n"
        "| 初审人 | 李四 |\n\n"
        "河南物流职业学院教务处  制\n\n"
        "2026年4月\n\n"
        "航空物流管理专业人培方案制（修）订说明\n\n"
        "## 一、编制依据\n\n"
        "正文内容。\n"
    )
    plan = _plan(doc, strategy=tc.STRATEGY_STRUCTURE)
    meta = plan.chunks[0]
    assert meta.section == "文档信息"
    assert "文档标题：航空物流管理专业人才培养方案" in meta.text
    assert "编制单位：河南物流职业学院教务处" in meta.text
    assert "2026年4月" in meta.text
    assert "制（修）订人：张三" in meta.text
    # 封面整表不再进入索引，正文从第一个硬标题开始
    all_text = "\n".join(chunk.text for chunk in plan.chunks)
    assert "| 制（修）订人 |" not in all_text
    assert plan.chunks[1].section == "一、编制依据"
    assert plan.quality.profile.noise_chars > 0


def test_table_children_share_full_table_parent():
    rows = "\n".join(f"| 课程{index} | {index} |" for index in range(1, 40))
    doc = (
        "## 课程设置\n\n"
        "| 课程名称 | 学分 |\n"
        "| --- | --- |\n"
        f"{rows}\n"
    )
    plan = _plan(
        doc,
        strategy=tc.STRATEGY_STRUCTURE,
        max_chars=120,
        table_max_chars=300,
    )
    children = [chunk for chunk in plan.chunks if chunk.kind == "table"]
    assert len(children) > 1
    assert all(child.parent_text == children[0].parent_text for child in children)
    assert "课程1" in children[0].parent_text
    assert "课程39" in children[0].parent_text


def test_text_chunk_parent_is_the_whole_section():
    doc = "## 一、总则\n\n" + "总则正文。" * 120 + "\n"
    plan = _plan(doc, strategy=tc.STRATEGY_STRUCTURE, max_chars=200)
    assert len(plan.chunks) > 1
    for chunk in plan.chunks:
        assert chunk.parent_text == plan.chunks[0].parent_text
        assert "总则正文" in chunk.parent_text


def test_table_is_grouped_with_preceding_text():
    doc = (
        "## 四、方案审核\n\n"
        "方案经学校专业建设委员会审议通过后正式实施。\n\n"
        "| 姓名 | 单位 |\n"
        "| --- | --- |\n"
        "| 张三 | 某某学院 |\n"
    )
    plan = _plan(doc, strategy=tc.STRATEGY_STRUCTURE, table_max_chars=1600)
    assert len(plan.chunks) == 1
    chunk = plan.chunks[0]
    assert chunk.kind == "table"
    assert "方案经学校专业建设委员会审议通过" in chunk.text
    assert "| 姓名 |" in chunk.text


def test_oversized_header_falls_back_to_self_describing_rows():
    columns = [f"列{index}" for index in range(1, 40)]
    header = "| " + " | ".join(columns) + " |"
    separator = "| " + " | ".join("---" for _ in columns) + " |"
    row = "| " + " | ".join(f"值{index}" for index in range(1, 40)) + " |"
    doc = f"## 宽表\n\n{header}\n{separator}\n{row}\n"

    plan = _plan(
        doc,
        strategy=tc.STRATEGY_STRUCTURE,
        max_chars=120,
        table_max_chars=200,
    )
    table_chunks = [chunk for chunk in plan.chunks if chunk.kind == "table"]
    assert table_chunks
    assert any("列1：值1" in chunk.text for chunk in table_chunks)
    assert all(len(chunk.text) <= 200 for chunk in table_chunks)
    assert all(chunk.header_complete for chunk in table_chunks)


def test_table_row_is_never_cut_mid_cell():
    row = "| " + " | ".join(f"值{i}" for i in range(1, 20)) + " |"
    header = "| " + " | ".join(f"列{i}" for i in range(1, 20)) + " |"
    separator = "| " + " | ".join("---" for _ in range(19)) + " |"
    doc = f"## 表\n\n{header}\n{separator}\n{row}\n"

    plan = _plan(doc, strategy=tc.STRATEGY_STRUCTURE, table_max_chars=180)
    for chunk in plan.chunks:
        if chunk.kind != "table":
            continue
        for line in chunk.text.splitlines():
            pipes = line.count("|")
            # 要么是完整的 20 列表格行，要么是「列名：值」的自描述行——
            # 不允许出现被拦腰截断的半个表格行
            assert pipes in (0, 20), line


# ── 自动策略 ─────────────────────────────────────────────────────────────────


def test_auto_prefers_structure_for_table_heavy_document():
    prose = "本专业面向航空物流产业，培养高技能人才。" * 200  # 约 4,000 字
    rows = "\n".join(f"| 课程{index} | {index} | 必修 |" for index in range(1, 800))
    doc = (
        f"## 培养目标\n\n{prose}\n\n"
        "## 课程设置\n\n"
        "| 课程名称 | 学分 | 课程性质 |\n"
        "| --- | --- | --- |\n"
        f"{rows}\n"
    )
    calls = []

    def embed(texts):
        calls.append(texts)
        return [[1.0, 0.0] for _ in texts]

    plan = _plan(doc, embedder=embed, strategy=tc.STRATEGY_AUTO)
    assert plan.strategy == tc.STRATEGY_STRUCTURE
    assert plan.quality.semantic_used is False
    assert calls == []
    assert "表格占比高" in (plan.quality.semantic_fallback_reason or "")


def test_auto_uses_semantic_for_prose_document():
    prose = "这一段讨论减速器的选型与扭矩换算。" * 150
    doc = f"## 机械设计\n\n{prose}\n\n## 会计基础\n\n{prose}\n"
    calls = []

    def embed(texts):
        calls.append(texts)
        return [[1.0, 0.0] for _ in texts]

    plan = _plan(doc, embedder=embed, strategy=tc.STRATEGY_AUTO)
    assert plan.strategy == tc.STRATEGY_SEMANTIC
    assert plan.quality.semantic_used is True
    assert calls


def test_semantic_falls_back_when_embedder_missing():
    plan = _plan("## 标题\n\n" + "正文内容。" * 100, strategy=tc.STRATEGY_SEMANTIC)
    assert plan.strategy == tc.STRATEGY_STRUCTURE
    assert plan.quality.semantic_used is False
    assert "未配置可用的向量模型" in (plan.quality.semantic_fallback_reason or "")


def test_fixed_strategy_is_gone():
    assert not hasattr(tc, "STRATEGY_FIXED")
    assert tc.normalize_strategy("fixed") == tc.STRATEGY_AUTO


# ── 打包不变量 ───────────────────────────────────────────────────────────────


def test_chunks_respect_limits_and_keep_section_paths():
    doc = (
        "## 一、总则\n\n" + "这是总则正文。" * 120 + "\n\n"
        "## 二、细则\n\n" + "这是细则正文。" * 120 + "\n"
    )
    chunks = _chunks(doc, strategy=tc.STRATEGY_STRUCTURE, max_chars=300)
    assert chunks
    assert all(len(chunk.text) <= 300 for chunk in chunks)
    assert any("一、总则" in chunk.section for chunk in chunks)
    assert any("二、细则" in chunk.section for chunk in chunks)


def test_heading_only_chunks_are_dropped():
    doc = "## 只有标题的一节\n\n## 另一节\n\n这一节有真正的正文内容，长度足够单独成块。"
    chunks = _chunks(doc, strategy=tc.STRATEGY_STRUCTURE, max_chars=200)
    assert all(tc._has_body(chunk.text) for chunk in chunks)


# ── 配置 ─────────────────────────────────────────────────────────────────────


def test_auto_tunes_short_prose_budget():
    doc = "## 短文\n\n" + "这是一段很短的正文。" * 100
    plan = _plan(doc, strategy=tc.STRATEGY_AUTO)
    assert plan.quality.auto_tuned is True
    assert plan.quality.effective_max_chars == 384


def test_auto_widens_budget_for_wide_tables():
    columns = [f"列{index}" for index in range(1, 30)]
    header = "| " + " | ".join(columns) + " |"
    separator = "| " + " | ".join("---" for _ in columns) + " |"
    row = "| " + " | ".join(f"值{index}" for index in range(1, 30)) + " |"
    doc = f"## 宽表\n\n{header}\n{separator}\n{row}\n"
    plan = _plan(doc, strategy=tc.STRATEGY_AUTO)
    assert plan.quality.effective_table_max_chars >= 1600


def test_explicit_budget_is_not_overridden_by_auto():
    options = tc.ChunkOptions(
        strategy=tc.STRATEGY_AUTO,
        max_chars=300,
        table_max_chars=600,
        max_chars_explicit=True,
        table_max_chars_explicit=True,
    )
    plan = tc.plan_chunks("## 短文\n\n" + "正文。" * 100, options)
    assert plan.quality.effective_max_chars == 300
    assert plan.quality.effective_table_max_chars == 600


def test_missing_table_separator_uses_self_describing_rows():
    doc = "## 表\n\n| 列1 | 列2 | 列3 |\n| 值1 | 值2 | 值3 |\n"
    plan = _plan(doc, strategy=tc.STRATEGY_STRUCTURE, table_max_chars=120)
    table_chunks = [chunk for chunk in plan.chunks if chunk.kind == "table"]
    assert table_chunks
    assert any("列1：值1" in chunk.text for chunk in table_chunks)
    assert all(chunk.header_complete for chunk in table_chunks)


def test_options_from_config_defaults_to_auto_and_table_budget():
    options = tc.options_from_config({})
    assert options.strategy == tc.STRATEGY_AUTO
    assert options.max_chars == settings.DOCUMENT_CHUNK_MAX_CHARS
    assert options.table_max_chars >= settings.DOCUMENT_TABLE_CHUNK_MAX_CHARS


def test_options_from_config_reads_table_budget():
    options = tc.options_from_config(
        {"chunkStrategy": "structure", "maxChunkSize": 400, "tableChunkSize": 1600}
    )
    assert options.strategy == tc.STRATEGY_STRUCTURE
    assert options.max_chars == 400
    assert options.table_max_chars == 1600


def test_table_budget_never_below_text_budget():
    options = tc.options_from_config({"maxChunkSize": 800, "tableChunkSize": 200})
    assert options.table_max_chars == 800
