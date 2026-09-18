"""文档分块策略的单元测试。

补上这块的原因：`text_chunker` 之前**一个用例都没有**（`test_import_config_contract.py`
只断言 payload 能过后端校验，从不检查真正切出来的块），参数接错、策略没生效这类
问题可以一直躺着不被发现。

这里盯三件事：
1. 两种策略真的各自生效、参数真的改变结果（不是接了参数不用）；
2. 每块都带出所属标题路径（section），检索命中后能定位「在文档哪一节」；
3. 边界与兜底：脏参数回落默认值、未知策略回落语义切分、重叠超限被夹住。
"""
import pytest

from app.core.config import settings
from app.services import text_chunker as tc

STRUCTURED_DOC = """# 第 3 章 传动方案

## 3.1 概述

减速器的作用是把电机的高转速降下来，同时放大扭矩。选型时要同时看扭矩、转速和安装空间三个约束。

## 3.2 方案对比

| 方案 | 传动比 | 效率 |
| --- | --- | --- |
| 齿轮 | 20:1 | 0.96 |

## 3.3 计算示例

```python
ratio = 1450 / 72.5
```
"""

# 定长/重叠的用例需要一篇够长的文档：太短时叠加重叠只是让最后一块变长，
# 块数不变，看不出参数到底有没有生效（194 字时 seg=120 下 0 和 30 都是 2 块）。
LONG_DOC = STRUCTURED_DOC * 3


def _texts(chunks):
    return [c.text for c in chunks]


def _chunk(doc, **kwargs):
    options = tc.ChunkOptions(**kwargs)
    return tc.chunk_markdown(doc, options)


# ── fixed：定长与重叠 ────────────────────────────────────────────────


def test_fixed_length_tracks_segment_length():
    """分段长度真的决定块长，不是接了参数不用。"""
    chunks = _chunk(STRUCTURED_DOC, strategy=tc.STRATEGY_FIXED, segment_length=120, overlap_chars=0)
    assert chunks
    assert all(len(c.text) <= 120 for c in chunks)
    # 除最后一块外都应当接近上限——否则说明参数没生效
    assert all(len(c.text) > 80 for c in chunks[:-1]), [len(c.text) for c in chunks]


def test_fixed_overlap_produces_more_chunks():
    """重叠会产生更多块（相邻块内容重复），这是重叠生效的直接证据。"""
    base = _chunk(LONG_DOC, strategy=tc.STRATEGY_FIXED, segment_length=60, overlap_chars=0)
    with_overlap = _chunk(LONG_DOC, strategy=tc.STRATEGY_FIXED, segment_length=60, overlap_chars=30)
    assert len(with_overlap) > len(base), (len(base), len(with_overlap))


def test_fixed_overlap_is_clamped_to_half_of_segment():
    """重叠超过分段长度一半会被夹住，避免块数失控。

    60 / 40 若不夹取，每块只前进 20 字，一篇短文能切出几十块。
    """
    clamped = _chunk(LONG_DOC, strategy=tc.STRATEGY_FIXED, segment_length=60, overlap_chars=40)
    half = _chunk(LONG_DOC, strategy=tc.STRATEGY_FIXED, segment_length=60, overlap_chars=30)
    no_overlap = _chunk(LONG_DOC, strategy=tc.STRATEGY_FIXED, segment_length=60, overlap_chars=0)
    # 夹到 30（= 60//2）后与显式传 30 完全一样，且确实比不叠加重叠多
    assert len(clamped) == len(half)
    assert len(clamped) > len(no_overlap)


def test_fixed_section_follows_chunk_start():
    """每块的 section 取「起点落在哪个结构块里」，标题路径要带出来。"""
    chunks = _chunk(STRUCTURED_DOC, strategy=tc.STRATEGY_FIXED, segment_length=120, overlap_chars=0)
    assert any(c.section for c in chunks), [(c.section, c.text[:20]) for c in chunks]


# ── semantic：结构与灵敏度 ───────────────────────────────────────────


def test_semantic_sensitivity_changes_chunking():
    """灵敏度必须改变切分结果——它现在只是「目标字数比例」，但得真的生效。"""
    high = _chunk(
        STRUCTURED_DOC, strategy=tc.STRATEGY_SEMANTIC, max_chars=120, sensitivity=tc.SENSITIVITY_HIGH
    )
    low = _chunk(
        STRUCTURED_DOC, strategy=tc.STRATEGY_SEMANTIC, max_chars=120, sensitivity=tc.SENSITIVITY_LOW
    )
    assert len(high) >= len(low)
    assert _texts(high) != _texts(low)


def test_semantic_respects_max_chars():
    """单块不超过 max_chars（超长结构块会被拆）。"""
    chunks = _chunk(STRUCTURED_DOC, strategy=tc.STRATEGY_SEMANTIC, max_chars=100)
    assert all(len(c.text) <= 100 for c in chunks), [len(c.text) for c in chunks]


def test_semantic_records_heading_path():
    """每块都记住所属标题路径，检索命中后才能定位「在文档哪一节」。"""
    chunks = _chunk(STRUCTURED_DOC, strategy=tc.STRATEGY_SEMANTIC, max_chars=512)
    assert any("第 3 章 传动方案" in c.section for c in chunks), [
        (c.section, c.text[:20]) for c in chunks
    ]


def test_heading_only_chunks_are_dropped():
    """只有标题、没有正文的块没有检索价值，不该进库。"""
    doc = "# 标题一\n\n只有一行正文，够长了够长了够长了。\n\n# 标题二\n\n这段也有正文，同样够长了够长。\n"
    chunks = _chunk(doc, strategy=tc.STRATEGY_SEMANTIC, max_chars=512)
    assert all(tc._has_body(c.text) for c in chunks), [c.text for c in chunks]


# ── 参数解析与兜底 ───────────────────────────────────────────────────


def test_timeline_strategy_falls_back_to_semantic_for_documents():
    """timeline 是音视频专用；文档侧收到要回落语义切分而不是切出空结果。"""
    chunks = _chunk(
        STRUCTURED_DOC,
        strategy=tc.normalize_strategy("timeline"),
        max_chars=512,
    )
    semantic = _chunk(STRUCTURED_DOC, strategy=tc.STRATEGY_SEMANTIC, max_chars=512)
    assert _texts(chunks) == _texts(semantic)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"chunkStrategy": "NOPE"},
        {"chunkStrategy": "fixed", "segmentLength": -5, "overlapChars": "x"},
        {"semanticSensitivity": "???"},
    ],
)
def test_dirty_options_fall_back_to_defaults(config):
    """脏参数一律回落到安全默认值，不能抛异常、也不能产生 0 长块。"""
    options = tc.options_from_config(config)
    assert options.strategy in tc.STRATEGIES
    assert options.max_chars >= 1
    assert options.segment_length >= 1
    assert 0 <= options.overlap_chars < options.segment_length
    assert options.sensitivity in tc.SENSITIVITY_FILL


def test_options_from_config_reads_wizard_payload():
    """向导发下来的键名要能被认出来（camelCase），一项不落。"""
    options = tc.options_from_config(
        {
            "chunkStrategy": "fixed",
            "segmentLength": 300,
            "overlapChars": 60,
            "maxChunkSize": 400,
            "semanticSensitivity": "high",
        }
    )
    assert options.strategy == "fixed"
    assert options.segment_length == 300
    assert options.overlap_chars == 60
    assert options.max_chars == 400
    assert options.sensitivity == "high"


def test_overlap_not_smaller_than_segment_is_reduced():
    """重叠不小于分段长度时会被夹小，否则滑窗几乎不前进。"""
    options = tc.options_from_config({"segmentLength": 100, "overlapChars": 300})
    assert options.overlap_chars < options.segment_length


@pytest.mark.parametrize(
    "config, strategy",
    [
        ({"chunkStrategy": "semantic", "maxChunkSize": 120, "semanticSensitivity": "high"}, "semantic"),
        ({"chunkStrategy": "fixed", "segmentLength": 120, "overlapChars": 0}, "fixed"),
    ],
)
def test_wizard_config_reaches_the_right_strategy(config, strategy):
    """从向导发下来的 config 一路走到切块：策略被正确选中，且真的切出了块。

    这是最贴近真实链路的一层——`document_indexer` 就是
    `options_from_config(config)` + `chunk_markdown(markdown, options)` 这两步。
    """
    options = tc.options_from_config(config)
    assert options.strategy == strategy
    chunks = tc.chunk_markdown(STRUCTURED_DOC, options)
    assert chunks, "向导配置下不该切出空结果"
    assert [c.index for c in chunks] == list(range(len(chunks))), "块序号必须连续"


def test_retired_qa_strategy_falls_back_to_semantic():
    """已下线的 qa 策略若还残留在旧 payload 里，回落语义切分而不是报错或切出空结果。

    向导里「问答对切分」已经撤掉，但历史任务、旧的客户端缓存可能还带着这个值。
    """
    assert "qa" not in tc.STRATEGIES
    options = tc.options_from_config({"chunkStrategy": "qa"})
    assert options.strategy == tc.STRATEGY_SEMANTIC
    assert tc.chunk_markdown(STRUCTURED_DOC, options)


def test_empty_markdown_yields_no_chunks():
    """空正文不该产块，也不该报错。"""
    assert tc.chunk_markdown("", tc.ChunkOptions()) == []
    assert tc.chunk_markdown("   \n\n  ", tc.ChunkOptions()) == []


# ── 本轮修复：句末判定、内容不丢、参数单调、结构块不腰斩 ────────────────
#
# 这些用例对应一次审计发现的问题，每条都能在修复前复现失败：
# 英文句末不认、尾部内容被静默丢弃、重叠夹取非单调、表格丢表头、代码围栏被切断、
# 分段长度过小时整篇丢空、section 标签指错节。


def test_sentence_end_accepts_ascii_period_only_before_a_space():
    """ASCII 句点算句末，但后面紧跟着数字/字母时不算——否则 3.14、e.g. 会被切坏。"""
    assert tc._is_sentence_end("end. next", 4)
    assert tc._is_sentence_end("end.", 4)          # 句末就是结尾
    assert tc._is_sentence_end("end.\n", 4)        # 后面是换行
    assert not tc._is_sentence_end("3.14", 2)      # 小数点
    assert not tc._is_sentence_end("e.g. word", 2)  # 缩写
    assert not tc._is_sentence_end("U.S. Army", 2)
    assert tc._is_sentence_end("中文。", 3)          # 中文句号照旧
    assert tc._is_sentence_end("中文…", 3)          # 省略号


def test_fixed_breaks_english_at_sentence_end():
    """修复前：英文句点不在句末集合里，切点只能落在词间空白上。

    句点正好在回看窗口内时，认它才会切在句点之后（尾字符 `.`）。
    注意句点后面必须跟空白才算句末——紧跟字母/数字的句点会被当成缩写或小数，
    见 `test_sentence_end_accepts_ascii_period_only_before_a_space`。
    """
    doc = "A" * 88 + ". " + "B" * 60
    chunks = _chunk(doc, strategy=tc.STRATEGY_FIXED, segment_length=100, overlap_chars=0)
    assert chunks[0].text.endswith("."), chunks[0].text[-20:]


def test_fixed_does_not_break_a_decimal_number():
    """句点后面是数字时不能切——不然 3.14 会变成「3.」+「14」。"""
    doc = "The measured diameter is exactly " + "3.1415926535" * 12
    chunks = _chunk(doc, strategy=tc.STRATEGY_FIXED, segment_length=100, overlap_chars=0)
    for chunk in chunks:
        assert not chunk.text.endswith("3."), chunk.text[-20:]


def test_fixed_keeps_a_short_tail():
    """结尾不足 min_chars 的那一小段是真实内容，必须保留（修复前被静默丢掉）。"""
    for tail in ("ABCDEFG", "ABCDEFGHIJKLMN"):
        doc = "1" * 200 + tail
        chunks = _chunk(doc, strategy=tc.STRATEGY_FIXED, segment_length=100, overlap_chars=0)
        assert any(tail in c.text for c in chunks), [c.text[-20:] for c in chunks]


def test_short_middle_chunk_is_merged_not_dropped():
    """过短的中间块会被并进相邻块，而不是丢掉。"""
    doc = "# 甲\n\n短句。\n\n" + ("减速器扭矩核算与轴承选型说明。" * 6)
    chunks = _chunk(doc, strategy=tc.STRATEGY_FIXED, segment_length=100, overlap_chars=0)
    blob = "".join("".join(c.text.split()) for c in chunks)
    assert "短句。" in blob


def test_fixed_tiny_segment_does_not_empty_the_document():
    """分段长度比 min_chars 还小时也不能整篇丢空（修复前 seg<15 会切出 0 块）。"""
    doc = "减速器扭矩核算与轴承选型说明。" * 20
    for segment in (8, 10, 14):
        chunks = _chunk(doc, strategy=tc.STRATEGY_FIXED, segment_length=segment, overlap_chars=0)
        assert chunks, f"segment_length={segment} 不该切出空结果"
        blob = "".join("".join(c.text.split()) for c in chunks)
        assert "轴承选型" in blob


def test_overlap_clamp_is_monotonic():
    """请求的重叠越大，生效值不该反而更小（修复前 99→50、150→25）。"""
    effective = []
    for overlap in (0, 40, 50, 51, 60, 99, 100, 150, 999):
        options = tc.options_from_config(
            {"chunkStrategy": "fixed", "segmentLength": 100, "overlapChars": overlap}
        )
        effective.append(options.overlap_chars)
    assert effective == sorted(effective), effective
    assert effective[-1] == 50  # 夹到分段长度的一半
    assert tc._clamp_overlap(40, 100) == 40
    assert tc._clamp_overlap(60, 100) == 50


def test_fixed_section_label_is_the_dominant_one():
    """块横跨两节时，标签取块内占比最大的那节，而不是块起点那节。

    修复前：起点在甲节、大半内容是乙节的块会被标成甲节，检索结果里
    「在文档的哪一节」就是错的。
    """
    short_a = "甲节内容：" + ("减速器扭矩核算。") * 4
    long_b = "乙节内容：" + ("凭证装订与档案归档流程说明。") * 14
    doc = f"# 甲\n\n{short_a}\n\n# 乙\n\n{long_b}"
    chunks = _chunk(doc, strategy=tc.STRATEGY_FIXED, segment_length=250, overlap_chars=0)
    first = chunks[0]
    assert first.text.lstrip().startswith("# 甲")       # 起点在甲节
    assert first.section == "乙", first.section          # 但大半内容是乙节


def test_fixed_never_ends_a_chunk_on_a_heading():
    """标题要跟着它下面那一节走，不能孤零零挂在上一块的末尾。"""
    for segment in (60, 100, 200):
        chunks = _chunk(STRUCTURED_DOC, strategy=tc.STRATEGY_FIXED,
                        segment_length=segment, overlap_chars=0)
        for chunk in chunks[:-1]:
            last_line = chunk.text.splitlines()[-1].strip()
            assert not tc._HEADING_RE.match(last_line), (segment, last_line)


TABLE_DOC = (
    "# 报价表\n\n"
    + "\n".join(
        ["| 型号 | 额定扭矩 | 转速 | 单价 |", "| --- | --- | --- | --- |"]
        + [f"| RV-{40 + i} | {120 + i * 7} N·m | {1450 - i * 30} rpm | {880 + i * 45} 元 |" for i in range(12)]
    )
    + "\n\n以上价格含税，有效期为报价日起三十个自然日。"
)

CODE_DOC = (
    "# 取数脚本\n\n```python\n"
    + "\n".join(
        [
            "import pandas as pd",
            "def load(path: str) -> pd.DataFrame:",
            "    frame = pd.read_csv(path, encoding='utf-8')",
            "    frame = frame.dropna(subset=['id'])",
            "    frame['created_at'] = pd.to_datetime(frame['created_at'])",
            "    return frame.sort_values('created_at').reset_index(drop=True)",
        ]
    )
    + "\n```\n\n脚本会按创建时间排序，缺失 id 的行会被丢弃。"
)


def test_fixed_table_chunks_all_carry_the_header():
    """超长表格被切开时，每一块都要带表头——否则那串数字没有列名。"""
    chunks = _chunk(TABLE_DOC, strategy=tc.STRATEGY_FIXED, segment_length=120, overlap_chars=0)
    with_rows = [c for c in chunks if "| RV-" in c.text]
    assert len(with_rows) > 1, [len(c.text) for c in chunks]
    for chunk in with_rows:
        assert "| 型号 | 额定扭矩 | 转速 | 单价 |" in chunk.text, chunk.text[:60]


def test_semantic_table_chunks_also_carry_the_header():
    """块感知切分是两个策略共用的，语义切分同样不该产出没有列名的表格块。"""
    chunks = _chunk(TABLE_DOC, strategy=tc.STRATEGY_SEMANTIC, max_chars=120)
    for chunk in chunks:
        if "| RV-" in chunk.text:
            assert "| 型号 |" in chunk.text, chunk.text[:60]


def test_fixed_code_chunks_have_balanced_fences():
    """代码块被切开时，每一块都要自带围栏（修复前会出现孤立的 ```）。"""
    chunks = _chunk(CODE_DOC, strategy=tc.STRATEGY_FIXED, segment_length=120, overlap_chars=0)
    for chunk in chunks:
        assert chunk.text.count("```") % 2 == 0, chunk.text


def test_length_cap_holds_even_with_structures():
    """表格 / 代码块走的是「保护片段」这条路，但分段长度仍是硬上限。"""
    for doc in (TABLE_DOC, CODE_DOC, STRUCTURED_DOC):
        for segment in (60, 120, 512):
            chunks = _chunk(doc, strategy=tc.STRATEGY_FIXED,
                            segment_length=segment, overlap_chars=0)
            assert all(len(c.text) <= segment for c in chunks), (segment, [len(c.text) for c in chunks])


def test_fixed_keeps_every_paragraph_of_a_structured_doc():
    """结构块多的文档也不能丢内容。"""
    for segment in (60, 120, 512):
        chunks = _chunk(STRUCTURED_DOC, strategy=tc.STRATEGY_FIXED,
                        segment_length=segment, overlap_chars=0)
        blob = "".join("".join(c.text.split()) for c in chunks)
        for line in ("减速器的作用是把电机的高转速降下来", "ratio = 1450 / 72.5", "| 齿轮 | 20:1 | 0.96 |"):
            assert "".join(line.split()) in blob, (segment, line)
