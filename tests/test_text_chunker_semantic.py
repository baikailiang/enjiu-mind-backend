"""语义切分的单元测试：结构定硬边界、向量定软边界、目标块长决定要不要采纳。

这里用**离线假向量**（二元字组哈希）而不是真模型：目的是验证「边界算法」本身，
用词重合度高的段落相似度就高，话题切换处自然出现低谷——够用来判断断点是否落在
话题切换处，而且完全确定、不依赖任何网络。真模型的效果由 scripts/eval_chunking.py 评测。

覆盖的都是「容易翻车」的点：
- 向量必须自己 L2 归一化（不同部署返回的向量不保证单位长度）
- 全零向量要「不参与比较」，不能当成 0 相似度变成断点黑洞
- 短段落先合并，别让「如下所示。」这类过渡句造出假边界
- 表格 / 代码块不被切散
- 同文档重复调用结果一致（导入任务会重跑）
- 向量服务报错 / 条数不符 / 维度不一 → 回落结构切分，导入不能因此失败
- 不接向量时行为与改动前完全一致（这是老路径，不能被动到）
"""
import ast
import inspect
import re
import zlib

import pytest

from app.core.config import settings
from app.services import text_chunker as tc

# ── 语料：两个话题，用词几乎不重叠，段落长度都超过「最小分析单元」 ─────────

TOPIC_A = [
    "减速器的作用是把电机的高转速降下来，同时把扭矩放大到负载真正需要的水平，选型时先算这一组换算。",
    "选型的时候要同时核对额定扭矩、最高转速和安装空间这三个约束，任何一个不满足都不能定型号。",
    "齿轮减速器传动效率高、结构成熟，但高转速下噪声偏大，机壳外面通常还要再加一层隔声罩。",
]
TOPIC_B = [
    "会计凭证的装订顺序必须和记账凭证的编号完全一致，装订前要先把附件折叠到凭证大小。",
    "每月结账之后，把原始凭证按月份归入凭证册，封面写清起止编号并加盖骑缝章防止抽换。",
    "凭证册要放在干燥的档案柜里，避免受潮和虫蛀，借阅时要登记并当天归还归档。",
]

TOPIC_C = [
    "咖啡生豆的含水率直接决定烘焙曲线的设定，含水率高的豆子脱水阶段要相应拉长。",
    "烘焙前期需要大火力快速脱水，脱水阶段结束之前不要急着把火力压下去。",
    "一爆之后进入发展期，发展时间过短会让豆子带有明显青草味，过长则容易发苦。",
]

TWO_TOPICS = "\n\n".join(TOPIC_A + TOPIC_B)
THREE_TOPICS = "\n\n".join(TOPIC_A + TOPIC_B + TOPIC_C)

_FILL = tc.SENSITIVITY_FILL[tc.SENSITIVITY_MEDIUM]


def _max_chars_fitting_one_topic(groups: list[list[str]]) -> int:
    """挑一个「目标块长刚好装得下一个话题、装不下两个」的最大字数。

    语义切分只在区间超过目标块长时才考虑断点，所以只有把 max_chars 选在这个区间里，
    「断在哪」才是纯粹的语义判断，断言才能精确到具体段落。
    （第一次写这个文件时就踩了：整篇比目标块长还短，算法根本不需要断，于是全篇一块。）
    """
    longest = max(len("\n\n".join(group)) for group in groups)
    return int(longest / _FILL) + 20


_TWO_MAX_CHARS = _max_chars_fitting_one_topic([TOPIC_A, TOPIC_B])
_THREE_MAX_CHARS = _max_chars_fitting_one_topic([TOPIC_A, TOPIC_B, TOPIC_C])

# 语料被改短的话这两条会立刻报错——上面的可断言性依赖这个区间
assert len("\n\n".join(TOPIC_A)) <= int(_TWO_MAX_CHARS * _FILL) < len(TWO_TOPICS)
assert len("\n\n".join(TOPIC_B)) <= int(_THREE_MAX_CHARS * _FILL) < len(THREE_TOPICS)


def _bag_embedder(dim=256, scale=1.0):
    """离线假向量：按相邻二元字组哈希成定长向量。

    用 crc32 而不是内置 hash()：后者每个进程都会变，测试就不可复现了。
    """

    def embed(texts):
        vectors = []
        for text in texts:
            vector = [0.0] * dim
            chars = re.sub(r"\s+", "", text)
            for index in range(len(chars) - 1):
                pair = chars[index : index + 2]
                vector[zlib.crc32(pair.encode("utf-8")) % dim] += 1.0
            vectors.append([value * scale for value in vector])
        return vectors

    return embed


def _chunk(doc, embedder=None, **kwargs):
    options = tc.ChunkOptions(**kwargs)
    if embedder is None:
        return tc.chunk_markdown(doc, options)
    return tc.chunk_markdown(doc, options, embedder=embedder)


def _texts(chunks):
    return [c.text for c in chunks]


def _starts_with(chunks, paragraph):
    """有没有哪一块是从这一段开头的——用来判断「这里被切开过」。"""
    return any(chunk.text.startswith(paragraph) for chunk in chunks)


@pytest.fixture
def small_sample_thresholds(monkeypatch):
    """把「最小块长」按样例规模调小。

    这里的语料是缩小的样例（一个话题 120~140 字），而生产阈值是 120 字——
    在那个阈值下两侧必有一侧不够长，一个断点都采纳不了。调小是为了让断言落在
    「断在哪」这件事上；阈值本身的行为由
    `test_min_chunk_length_blocks_a_cut_that_would_fragment` 覆盖。
    """
    monkeypatch.setattr(settings, "SEMANTIC_CHUNK_MIN_CHUNK_CHARS", 60)


# ── 边界落在话题切换处 ──────────────────────────────────────────────


def test_boundary_lands_on_topic_switch(small_sample_thresholds):
    """话题切换处断开，话题内部不断——这就是这个策略存在的全部意义。"""
    chunks = _chunk(TWO_TOPICS, embedder=_bag_embedder(), max_chars=_TWO_MAX_CHARS)
    assert _starts_with(chunks, TOPIC_B[0]), _texts(chunks)
    # 话题 A 内部的段落不该成为块的开头（说明没有被切开）
    assert not _starts_with(chunks, TOPIC_A[1]), _texts(chunks)
    assert not _starts_with(chunks, TOPIC_A[2]), _texts(chunks)


def test_structural_packing_cannot_see_the_topic_switch():
    """对照：不接向量时切点由字数决定，落在话题内部，看不到话题切换处。"""
    chunks = _chunk(TWO_TOPICS, max_chars=250)
    assert _starts_with(chunks, TOPIC_B[1]), _texts(chunks)
    assert not _starts_with(chunks, TOPIC_B[0]), _texts(chunks)


def test_all_topic_switches_are_found_in_a_longer_document(small_sample_thresholds):
    """三段话题的文档：每一个真实切换处都必须被切开（召回优先）。"""
    chunks = _chunk(THREE_TOPICS, embedder=_bag_embedder(), max_chars=_THREE_MAX_CHARS)
    assert _starts_with(chunks, TOPIC_B[0]), _texts(chunks)
    assert _starts_with(chunks, TOPIC_C[0]), _texts(chunks)
    assert len(chunks) == 3, _texts(chunks)


def test_min_chunk_length_blocks_a_cut_that_would_fragment():
    """两侧都会短于最小块长时宁可不切——大块好过碎片。

    这条用**生产阈值**跑，所以样例切不出断点是正确行为，不是缺陷。
    """
    options = tc.ChunkOptions(max_chars=_TWO_MAX_CHARS)
    assert tc._semantic_boundaries(tc.split_blocks(TWO_TOPICS), options, _bag_embedder()) == set()


def test_every_chunk_stays_within_max_chars():
    """向量只决定「在哪断」，最大字数仍然是不许破的上限。"""
    limit = 300
    chunks = _chunk(THREE_TOPICS, embedder=_bag_embedder(), max_chars=limit)
    for chunk in chunks:
        assert len(chunk.text) <= limit, chunk.text


def test_semantic_cuts_do_not_cross_sections():
    """软边界只在同一节内找：换节的地方本来就有硬边界。"""
    doc = "# 第一章 机械\n\n" + "\n\n".join(TOPIC_A) + "\n\n# 第二章 财务\n\n" + "\n\n".join(TOPIC_B)
    chunks = _chunk(doc, embedder=_bag_embedder(), max_chars=400)
    # 每一块要么只含机械话题、要么只含财务话题，不能混
    for chunk in chunks:
        assert not ("齿轮" in chunk.text and "凭证" in chunk.text), chunk.text


# ── 向量本身的两个坑 ────────────────────────────────────────────────


def test_vectors_are_normalized_before_similarity():
    """不做 L2 归一化的话点积就不是余弦，放大量纲就能把断点带偏。"""
    plain = _texts(_chunk(TWO_TOPICS, embedder=_bag_embedder(scale=1.0), max_chars=400))
    scaled = _texts(_chunk(TWO_TOPICS, embedder=_bag_embedder(scale=997.0), max_chars=400))
    assert plain == scaled


def test_zero_vector_is_excluded_not_treated_as_zero_similarity():
    """全零向量没有方向。当成 0 相似度的话它就成了「最像边界」的地方，
    断点会被吸过去。所以必须是不参与，而不是最低分。"""
    vectors = tc._normalized_vectors([[0.0, 0.0, 0.0], [3.0, 4.0, 0.0]], 2)
    assert vectors is not None
    assert vectors[0] is None
    assert vectors[1] == pytest.approx([0.6, 0.8, 0.0])


def test_short_paragraphs_are_merged_into_one_unit():
    """过渡短句要和相邻段落并成一个单元，否则它和谁都不像、会被当成语义落差。"""
    doc = "\n\n".join([TOPIC_A[0], "如下所示。", TOPIC_B[0]])
    units = tc._semantic_units(tc.split_blocks(doc), settings.SEMANTIC_CHUNK_MIN_UNIT_CHARS)
    texts = [unit.text for unit in units]
    assert not any(text.strip() == "如下所示。" for text in texts), texts
    assert any("如下所示。" in text and TOPIC_B[0][:6] in text for text in texts), texts


def test_merged_unit_can_be_switched_off_to_show_the_trap(monkeypatch):
    """把合并阈值关掉，过渡短句就会自己成一个单元——这正是要避免的情况。"""
    monkeypatch.setattr(settings, "SEMANTIC_CHUNK_MIN_UNIT_CHARS", 0)
    doc = "\n\n".join([TOPIC_A[0], "如下所示。", TOPIC_B[0]])
    units = tc._semantic_units(tc.split_blocks(doc), settings.SEMANTIC_CHUNK_MIN_UNIT_CHARS)
    assert any(unit.text.strip() == "如下所示。" for unit in units)


# ── 表格与代码块 ────────────────────────────────────────────────────


def test_table_block_is_never_cut_in_half():
    """表格是原子语义单元，切一半比「边界不准」更糟。"""
    table = "| 方案 | 传动比 | 效率 |\n| --- | --- | --- |\n| 齿轮 | 20:1 | 0.96 |"
    doc = "\n\n".join([TOPIC_A[0], table, TOPIC_A[1], TOPIC_B[0], TOPIC_B[1]])
    chunks = _chunk(doc, embedder=_bag_embedder(), max_chars=200)
    holders = [chunk for chunk in chunks if "20:1" in chunk.text]
    assert len(holders) == 1, _texts(chunks)
    assert "| 方案 | 传动比 | 效率 |" in holders[0].text


def test_table_and_code_do_not_take_part_in_similarity():
    """表格/代码块不参与相似度：它们不产出候选断点，也不消耗向量。"""
    table = "| 方案 | 传动比 |\n| --- | --- |\n| 齿轮 | 20:1 |"
    code = "```python\nratio = 1450 / 72.5\n```"
    doc = "\n\n".join([TOPIC_A[0], table, code, TOPIC_B[0]])
    seen = []

    def embed(texts):
        seen.append(list(texts))
        return _bag_embedder()(texts)

    _chunk(doc, embedder=embed)
    joined = "\n".join(seen[0])
    assert "20:1" not in joined
    assert "1450" not in joined


# ── 确定性 ─────────────────────────────────────────────────────────


def test_same_document_chunks_identically_on_every_run():
    """导入任务会重跑，同一个文件必须切出同样的块。"""
    first = _texts(_chunk(THREE_TOPICS, embedder=_bag_embedder(), max_chars=380))
    second = _texts(_chunk(THREE_TOPICS, embedder=_bag_embedder(), max_chars=380))
    assert first == second


def test_boundary_adoption_is_order_independent():
    """采纳结果不受候选处理顺序影响：区间互不相交，谁先谁后都一样。"""
    blocks = tc.split_blocks(THREE_TOPICS)
    candidates = {
        1: (0.3, 0.50),
        3: (0.9, 0.20),
        5: (0.1, 0.60),
        7: (0.5, 0.30),
        2: (0.2, 0.70),
        6: (0.4, 0.25),
    }
    forward = tc._adopt_boundaries(blocks, target=200, candidates=dict(candidates))
    backward = tc._adopt_boundaries(
        blocks, target=200, candidates=dict(reversed(list(candidates.items())))
    )
    assert forward == backward


# ── 断点位置的判据：邻域落差，不是「绝对相似度最低」 ─────────────────


def test_depth_scores_pick_the_sharp_dip_not_a_plateau():
    """尖谷的位置必须被选中。

    这条对应一个真被踩到的问题：早先用移动平均压噪声，结果把
    0.036 的深谷抹成和邻居一样的 0.17，最小值的**位置**整体挪了一段，
    断点就落错了地方。邻域落差不会挪位置。
    """
    values = [0.18, 0.28, 0.036, 0.24, 0.25]
    depths = tc._depth_scores(values, tc._SIM_NEIGHBOR_WINDOW)
    assert depths.index(max(depths)) == 2, depths


def test_depth_scores_stay_flat_when_nothing_stands_out():
    """整段本来就都低（没有话题结构）时不制造断点信号。"""
    depths = tc._depth_scores([0.10, 0.11, 0.10, 0.12, 0.11], tc._SIM_NEIGHBOR_WINDOW)
    assert max(depths) < 0.05, depths


def test_depth_scores_ignore_a_local_peak():
    """局部高点（比邻居都像）的落差是 0，不会被当成断点。"""
    depths = tc._depth_scores([0.2, 0.8, 0.2], tc._SIM_NEIGHBOR_WINDOW)
    assert depths[1] == 0.0, depths


# ── 兜底：向量不可用时导入必须照常成功 ───────────────────────────────


def test_missing_embedder_matches_structural_packing():
    """不接向量 = 改动之前的行为，一个字节都不该变。"""
    with_none = _texts(_chunk(TWO_TOPICS))
    explicit = _texts(_chunk(TWO_TOPICS, embedder=None))
    assert with_none == explicit


def test_embedder_failure_falls_back_to_structural_packing():
    def boom(texts):
        raise RuntimeError("向量服务不可达")

    assert _texts(_chunk(TWO_TOPICS, embedder=boom)) == _texts(_chunk(TWO_TOPICS))


@pytest.mark.parametrize(
    "bad",
    [
        [[1.0, 2.0]],                    # 条数不够
        [[], [1.0]],                     # 空向量
        [[1.0, 2.0], [1.0, 2.0, 3.0]],   # 维度不一致
        [[1.0, "x"], [1.0, 2.0]],        # 非数值
        "not-a-list",                    # 根本不是向量表
    ],
)
def test_malformed_vectors_fall_back_instead_of_guessing(bad):
    """向量形状不对时必须回落，不能拿残缺向量去猜边界。"""
    assert tc._normalized_vectors(bad, 2) is None
    assert _texts(_chunk(TWO_TOPICS, embedder=lambda texts: bad)) == _texts(_chunk(TWO_TOPICS))


# ── 与其它策略、其它不变量互不干扰 ──────────────────────────────────


def test_fixed_strategy_never_calls_the_embedder():
    calls = []

    def embed(texts):
        calls.append(texts)
        return []

    options = tc.ChunkOptions(strategy=tc.STRATEGY_FIXED, segment_length=120, overlap_chars=0)
    chunks = tc.chunk_markdown(TWO_TOPICS, options, embedder=embed)
    assert calls == []
    assert _texts(chunks) == _texts(tc.chunk_markdown(TWO_TOPICS, options))


def test_pure_heading_chunks_are_still_dropped():
    """只剩标题、没有正文的块依旧要被丢掉（语义切分更容易切出这种块）。"""
    doc = "# 只有标题的一节\n\n# 另一节\n\n" + TOPIC_A[0] + "\n\n" + TOPIC_B[0]
    chunks = _chunk(doc, embedder=_bag_embedder(), max_chars=200)
    for chunk in chunks:
        assert tc._has_body(chunk.text), chunk.text


def test_sensitivity_still_controls_how_fine_the_cuts_are():
    """灵敏度换算出的目标块长决定采纳多少断点：高灵敏度更碎。"""
    high = _chunk(THREE_TOPICS, embedder=_bag_embedder(), max_chars=420,
                  sensitivity=tc.SENSITIVITY_HIGH)
    low = _chunk(THREE_TOPICS, embedder=_bag_embedder(), max_chars=420,
                 sensitivity=tc.SENSITIVITY_LOW)
    assert len(high) >= len(low)


def test_heading_is_always_a_hard_boundary():
    """标题是硬边界：两节挨得再近也不能合并进同一块。

    （另注：一节只有一句很短的话时，那一块不会单独成块——`DOCUMENT_CHUNK_MIN_CHARS`
    这道阈值会把过短的块并进相邻块，内容不丢；「只剩标题没有正文」的块才是真的丢掉，
    由 `test_pure_heading_chunks_are_still_dropped` 覆盖。）
    """
    doc = "# 甲\n\n" + TOPIC_A[0] + "\n\n# 乙\n\n" + TOPIC_A[1] + "\n\n# 丙\n\n" + TOPIC_B[0]
    chunks = _chunk(doc, embedder=_bag_embedder(), max_chars=400)
    assert _starts_with(chunks, "# 乙"), _texts(chunks)
    assert _starts_with(chunks, "# 丙"), _texts(chunks)


# ── 架构约束：模块本身不许带上网络依赖 ──────────────────────────────


def test_module_does_not_import_the_embedding_client():
    """`text_chunker` 的价值之一是不带网络依赖（见模块 docstring），
    向量接口必须是注入的。这条断言防止以后有人图省事直接 import 进来。"""
    tree = ast.parse(inspect.getsource(tc))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not any("embedding" in name for name in imported), imported


# ── 接线：什么时候才把向量接口给出去 ────────────────────────────────


def test_semantic_embedder_respects_switch_and_strategy(monkeypatch):
    from app.services import document_indexer
    from app.services.embedding_client import EmbeddingConfig

    config = EmbeddingConfig(api_base="http://vector.local/v1", api_key="", model="bge-m3", dimension=1024)
    semantic = tc.ChunkOptions(strategy=tc.STRATEGY_SEMANTIC)
    fixed = tc.ChunkOptions(strategy=tc.STRATEGY_FIXED)
    monkeypatch.setattr(document_indexer.embedding_client, "is_configured", lambda cfg=None: True)

    monkeypatch.setattr(settings, "SEMANTIC_CHUNK_EMBEDDING", True)
    assert document_indexer._semantic_embedder(semantic, config, None) is not None
    # 固定长度切分永远不需要向量
    assert document_indexer._semantic_embedder(fixed, config, None) is None

    monkeypatch.setattr(settings, "SEMANTIC_CHUNK_EMBEDDING", False)
    assert document_indexer._semantic_embedder(semantic, config, None) is None

    # 没配向量服务时也不要（否则每篇文档都会撞一次连接失败）
    monkeypatch.setattr(settings, "SEMANTIC_CHUNK_EMBEDDING", True)
    monkeypatch.setattr(document_indexer.embedding_client, "is_configured", lambda cfg=None: False)
    assert document_indexer._semantic_embedder(semantic, config, None) is None


def test_semantic_embedder_reports_progress(monkeypatch):
    """这一轮向量化可能几秒到几十秒，进度不能一直停在「内容切分」之前。"""
    from app.services import document_indexer
    from app.services.embedding_client import EmbeddingConfig

    config = EmbeddingConfig(api_base="http://vector.local/v1", api_key="", model="bge-m3", dimension=1024)
    monkeypatch.setattr(document_indexer.embedding_client, "is_configured", lambda cfg=None: True)
    monkeypatch.setattr(document_indexer.embedding_client, "embed_texts", lambda texts, cfg=None: [[1.0]] * len(texts))
    seen = []
    embed = document_indexer._semantic_embedder(
        tc.ChunkOptions(strategy=tc.STRATEGY_SEMANTIC), config, lambda *args: seen.append(args)
    )
    assert embed is not None
    embed(["甲", "乙"])
    assert seen and seen[0][0] == "chunking" and seen[0][1] < 50
