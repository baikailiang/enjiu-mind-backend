"""
文档正文的分块：把解析出来的 Markdown 切成适合向量化的块。

音视频走时间轴分块（见 `transcript_chunker`），文档走这里。策略与参数都来自导入
向导「索引策略」那一步：

- `semantic` 语义切分：结构定「必断」（标题、换节），向量定「该断」（相邻段落的
  语义落差），灵敏度换算出的目标块长决定「要不要采纳这个断点」。
  没有可用的向量（没注入 / 算了失败）时，回落成「按结构 + 目标字数打包」。
- `fixed` 固定长度切分：在「不跨章节」的区间内按分段长度滑窗，相邻块重叠指定字数；
  超长的表格 / 代码块先切成自描述片段（表头重复、围栏闭合）再参与切分。

每块都记住它所属的标题路径（section），检索命中后能显示「在文档的哪一节」。
刻意只依赖标准库，好让不碰 docling 的模块也能引用——所以语义切分用的向量接口
是**注入**进来的（见 `chunk_markdown` 的 embedder 形参），这里不 import 向量客户端。
"""
import logging
import math
import re
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from app.core.config import settings

log = logging.getLogger(__name__)

STRATEGY_SEMANTIC = "semantic"
STRATEGY_FIXED = "fixed"
# 音视频专用，文档侧收到就回落语义切分
STRATEGY_TIMELINE = "timeline"
STRATEGIES = (STRATEGY_SEMANTIC, STRATEGY_FIXED)

SENSITIVITY_HIGH = "high"
SENSITIVITY_MEDIUM = "medium"
SENSITIVITY_LOW = "low"
# 语义灵敏度 -> 打包目标占最大字数的比例。
# 高灵敏度尽量让一个段落独占一块（切得细、边界准），低灵敏度把上下文尽量packed在一起
SENSITIVITY_FILL = {
    SENSITIVITY_HIGH: 0.35,
    SENSITIVITY_MEDIUM: 0.7,
    SENSITIVITY_LOW: 1.0,
}

# 语义边界用的向量接口：给一批文本，返回等长、等维的向量。由调用方注入
# （只在 worker 里接上 embedding_client），失败时抛异常即可，这里会回落结构切分。
Embedder = Callable[[list[str]], Sequence[Sequence[float]]]

# 判断「某个位置是不是语义落差」时，往两侧各看几个相邻对。
# 太窄会被单点噪声骗，太宽会把两个话题的落差混在一起
_SIM_NEIGHBOR_WINDOW = 2

# 句子结束符：切长块时优先在这些位置断开，别把一句话劈成两半。
# ASCII 句点不在这里——它必须看后一个字符，见 `_is_sentence_end`
_SENTENCE_END = "。！？；…!?;\n"
# 句点后面出现这些字符，才算一句话说完（"end. " 算，"3.14" / "e.g." / "U.S." 不算）
_SENTENCE_TAIL = " \t\r\n\"'”’)）]】"

# Markdown 图片：`![alt](path)`。路径对检索没有意义，只留 alt 文字
_IMAGE_RE = re.compile(r"!\[(?P<alt>[^\]]*)\]\([^)]*\)")
# docling 自动生成的图片名（picture_1 之类），当成没有 alt
_AUTO_ALT_RE = re.compile(r"^(picture|image|figure)[_\-]?\d*$", re.I)
# ATX 标题：`## 标题`
_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<title>.+?)\s*#*$")
# 代码块围栏
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


@dataclass(frozen=True)
class ChunkOptions:
    """一次文档分块的可调项，全部来自导入向导「索引策略」那一步。"""

    strategy: str = STRATEGY_SEMANTIC
    # semantic：单块最大字数（向导的 maxChunkSize）
    max_chars: int = 512
    # fixed：分段长度与重叠字数（向导的 segmentLength / overlapChars）
    segment_length: int = 512
    overlap_chars: int = 50
    # semantic：语义灵敏度
    sensitivity: str = SENSITIVITY_MEDIUM


@dataclass(frozen=True)
class TextChunk:
    """切出来的一块，就是向量库里的一条记录。"""

    index: int
    text: str
    # 所属标题路径，形如「第 3 章 > 3.2 传动方案」；没有标题时为空串
    section: str = ""


def _positive_int(value: object, default: int, *, minimum: int = 1) -> int:
    """把配置值转成正整数，脏数据回落默认值。"""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number >= minimum else default


def _clamp_overlap(overlap: int, segment: int) -> int:
    """重叠字数的唯一口径：最多取分段长度的一半。

    再大就没意义了——每块只往前挪一点点，一篇短文能切出上百块，向量化调用量和
    库里的冗余都会失控。**两处调用（`options_from_config` 与 `_fixed_chunks`）
    必须走这一个函数**：以前一处按 `segment//4` 夹、一处按 `segment//2` 夹，
    于是出现「请求 99 生效 50、请求 150 反而只生效 25」这种非单调行为。
    """
    return max(0, min(overlap, max(1, segment) // 2))


def normalize_strategy(value: object) -> str:
    """归一化切分策略。timeline 是音视频专用，文档侧回落语义切分。"""
    key = str(value or "").strip().lower()
    if key in STRATEGIES:
        return key
    if key == STRATEGY_TIMELINE:
        log.info("文档收到 timeline 切分策略（音视频专用），按语义切分处理")
    return STRATEGY_SEMANTIC


def options_from_config(config: dict) -> ChunkOptions:
    """从向导传下来的 config 里取出分块参数。

    这几项在表单里是平铺的（chunkStrategy / maxChunkSize / segmentLength /
    overlapChars / semanticSensitivity），取不到就用 settings 的默认值。
    """
    sensitivity = str(config.get("semanticSensitivity") or "").strip().lower()
    if sensitivity not in SENSITIVITY_FILL:
        sensitivity = SENSITIVITY_MEDIUM

    overlap = _positive_int(
        config.get("overlapChars"), settings.DOCUMENT_CHUNK_OVERLAP_CHARS, minimum=0
    )
    segment = _positive_int(
        config.get("segmentLength"), settings.DOCUMENT_CHUNK_SEGMENT_LENGTH
    )
    clamped = _clamp_overlap(overlap, segment)
    if clamped != overlap:
        log.warning(
            "重叠字数 %s 超过分段长度 %s 的一半，按 %s 处理", overlap, segment, clamped
        )
    overlap = clamped

    return ChunkOptions(
        strategy=normalize_strategy(config.get("chunkStrategy")),
        max_chars=_positive_int(
            config.get("maxChunkSize"), settings.DOCUMENT_CHUNK_MAX_CHARS
        ),
        segment_length=segment,
        overlap_chars=overlap,
        sensitivity=sensitivity,
    )


def _clean_line(line: str) -> str:
    """去掉图片链接里的路径，只留有意义的 alt 文字。

    `![picture_1](picture_1.png)` 这种自动生成的名字对检索是纯噪声，
    整条丢掉；`![受力分析图](x.png)` 则留下「受力分析图」。
    """

    def replace(match: re.Match) -> str:
        alt = match.group("alt").strip()
        return "" if not alt or _AUTO_ALT_RE.match(alt) else alt

    return _IMAGE_RE.sub(replace, line)


@dataclass
class _Block:
    """Markdown 里的一个结构块：一个段落、一张表、一段代码或一个标题。"""

    text: str
    section: str
    # 标题块的层级（1~6），普通内容为 0。层级用来判断该不该在这里断开
    heading_level: int = 0


def _section_path(stack: list[tuple[int, str]]) -> str:
    return " > ".join(title for _, title in stack)


def split_blocks(markdown: str) -> list[_Block]:
    """把 Markdown 拆成结构块，并给每块标上所属标题路径。

    代码块内部不按空行断（那会把代码切碎）；连续的表格行归成一块；
    标题自己成一块，好让语义切分在标题处断开。
    """
    blocks: list[_Block] = []
    stack: list[tuple[int, str]] = []
    buffer: list[str] = []
    in_fence = False
    in_table = False

    def flush() -> None:
        nonlocal in_table
        text = "\n".join(buffer).strip()
        buffer.clear()
        in_table = False
        if text:
            blocks.append(_Block(text=text, section=_section_path(stack)))

    for raw_line in markdown.splitlines():
        line = _clean_line(raw_line)

        if _FENCE_RE.match(line):
            in_fence = not in_fence
            buffer.append(line)
            if not in_fence:  # 围栏闭合，整段代码作为一块
                flush()
            continue
        if in_fence:
            buffer.append(line)
            continue

        heading = _HEADING_RE.match(line.strip())
        if heading:
            flush()
            level = len(heading.group("hashes"))
            title = heading.group("title").strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            blocks.append(
                _Block(text=line.strip(), section=_section_path(stack), heading_level=level)
            )
            continue

        is_table_row = line.lstrip().startswith("|")
        if not line.strip():
            flush()
            continue
        if in_table and not is_table_row:
            flush()
        in_table = is_table_row
        buffer.append(line)

    flush()
    return blocks


def _is_sentence_end(text: str, index: int) -> bool:
    """`text[index - 1]` 是不是一句话的结束位置（即可以从 index 处切开）。

    除了一般的句末标点，还要认 ASCII 句点——**但不能无条件认**：英文资料里
    `3.14`、`e.g.`、`U.S.`、`www.a.com` 都在句点处被切就会切坏。
    所以句点只在「后面是空白 / 行尾 / 收尾引号括号」时才算句子结束。
    以前句点不在集合里，英文文本的切点只能落在词间空白上，等于「避开句子中间」
    这条承诺对英文完全失效。
    """
    if index <= 0 or index > len(text):
        return False
    char = text[index - 1]
    if char in _SENTENCE_END:
        return True
    if char != ".":
        return False
    # 句点后必须紧跟空白或行尾；后面还有字（数字、字母）说明不是句末
    return index >= len(text) or text[index] in _SENTENCE_TAIL


def _cut_point(text: str, limit: int) -> int:
    """在 limit 附近找一个不劈开句子的切点，返回切到哪个下标（不含）。

    先往回找句末标点，再退一步找空白；都找不到（一长串没有标点的文本）就硬切。
    回看窗口取 limit 的三成，太大会让块长度参差不齐。
    """
    if len(text) <= limit:
        return len(text)
    window = max(1, limit // 3)
    for index in range(limit, limit - window, -1):
        if _is_sentence_end(text, index):
            return index
    for index in range(limit, limit - window, -1):
        if text[index - 1].isspace():
            return index
    return limit


def _split_long(text: str, limit: int) -> list[str]:
    """把超长的一块按句子边界切成多块。"""
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = _cut_point(rest, limit)
        parts.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()
    if rest.strip():
        parts.append(rest.strip())
    return [p for p in parts if p]


def _block_kind(block: _Block) -> str:
    """结构块的种类。判定口径与 `split_blocks` 保持一致。"""
    if block.heading_level:
        return "heading"
    if _FENCE_RE.match(block.text):
        return "code"
    if block.text.lstrip().startswith("|"):
        return "table"
    return "text"


def _is_table_separator(line: str) -> bool:
    """`| --- | :--: |` 这种表格分隔行。"""
    body = line.strip().strip("|").strip()
    if not body:
        return False
    allowed = set("-: ")
    return all(cell.strip() and set(cell.strip()) <= allowed for cell in body.split("|"))


def _split_table(text: str, limit: int) -> list[str]:
    """把超长表格按行切成几片，每片都带上表头与分隔行。

    不带表头的后半段只有一串数字，检索命中了也看不懂「155 N·m」属于哪一列；
    重复表头那几十个字的代价，比丢列名小得多。
    表头比预算还长、或单行就超过预算（合并单元格被压成超长行）时，退回按句子切。
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 3 or not _is_table_separator(lines[1]):
        return _split_long(text, limit)
    head = lines[:2]
    budget = limit - len("\n".join(head)) - 1
    if budget <= 0:
        return _split_long(text, limit)

    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for row in lines[2:]:
        if len(row) > budget:
            return _split_long(text, limit)
        if current and size + len(row) + 1 > budget:
            pieces.append("\n".join(head + current))
            current, size = [], 0
        current.append(row)
        size += len(row) + 1
    if current:
        pieces.append("\n".join(head + current))
    return [piece for piece in pieces if piece]


def _split_code(text: str, limit: int) -> list[str]:
    """把超长代码块按行切开，每片自带围栏（含语言标记）。

    直接按字数切会出现「开围栏在一片、闭围栏在另一片」，两片都不是合法 Markdown，
    代码本身还被从函数中间劈开。单行超预算时退回按句子切。
    """
    lines = text.splitlines()
    if len(lines) < 3:
        return _split_long(text, limit)
    opening = lines[0]
    closed = bool(_FENCE_RE.match(lines[-1]))
    closing = lines[-1] if closed else "```"
    body = lines[1:-1] if closed else lines[1:]
    budget = limit - len(opening) - len(closing) - 2
    if budget <= 0:
        return _split_long(text, limit)

    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for line in body:
        if len(line) > budget:
            return _split_long(text, limit)
        if current and size + len(line) + 1 > budget:
            pieces.append("\n".join([opening, *current, closing]))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        pieces.append("\n".join([opening, *current, closing]))
    return [piece for piece in pieces if piece]


def _split_block(block: _Block, limit: int) -> list[str]:
    """把一个结构块切成不超过 limit 的片段，尽量让它自解释。

    表格重复表头、代码重复围栏、正文按句子切开。长度没超就原样一片。
    """
    if len(block.text) <= limit:
        return [block.text]
    kind = _block_kind(block)
    if kind == "table":
        return _split_table(block.text, limit)
    if kind == "code":
        return _split_code(block.text, limit)
    return _split_long(block.text, limit)


@dataclass(frozen=True)
class _Unit:
    """语义边界分析的最小单元：一段正文（可能由几个短段并成），或一个原子块。"""

    text: str
    # 覆盖的 block 区间 [start, end)
    start: int
    end: int
    section: str
    # 表格 / 代码块：占位参与打包，但不参与相似度计算
    atomic: bool = False


def _semantic_units(blocks: list[_Block], min_unit_chars: int) -> list[_Unit]:
    """把结构块归成分析单元。

    连续正文段落攒够 min_unit_chars 才收一个单元——所以孤立的短段落会被并进
    相邻段落，不会自己带着一个「和谁都不像」的向量去参与比较；
    标题不成单元（它是硬边界）；表格与代码块各自成一个原子单元，只占位不比较。
    """
    units: list[_Unit] = []
    buffer: list[str] = []
    start = 0
    section = ""
    size = 0

    def flush(end: int) -> None:
        nonlocal size
        text = "\n\n".join(buffer).strip()
        buffer.clear()
        size = 0
        if text:
            units.append(_Unit(text=text, start=start, end=end, section=section))

    for index, block in enumerate(blocks):
        if block.heading_level:
            flush(index)
            section = block.section
            continue

        if _block_kind(block) != "text":
            flush(index)
            units.append(
                _Unit(
                    text=block.text,
                    start=index,
                    end=index + 1,
                    section=block.section,
                    atomic=True,
                )
            )
            section = block.section
            continue

        if buffer and (block.section != section or size >= min_unit_chars):
            flush(index)
        if not buffer:
            start = index
            section = block.section
        buffer.append(block.text)
        size += len(block.text)

    flush(len(blocks))
    return units


def _normalized_vectors(raw: object, expected: int) -> Optional[list[Optional[list[float]]]]:
    """校验注入进来的向量并做 L2 归一化。

    必须自己归一化：`embedding_client._parse_vectors` 只做类型转换，
    不同部署返回的向量不保证是单位长度，直接点积得到的就不是余弦相似度。
    形状不对（条数不符 / 维度不一 / 空向量）返回 None，由调用方回落结构切分——
    残缺的向量比没有向量更危险，它会悄悄把边界切到错的地方。
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != expected:
        return None
    vectors: list[Optional[list[float]]] = []
    width = 0
    for item in raw:
        if not isinstance(item, (list, tuple)) or not item:
            return None
        try:
            vector = [float(value) for value in item]
        except (TypeError, ValueError):
            return None
        if width == 0:
            width = len(vector)
        elif len(vector) != width:
            return None
        norm = math.sqrt(sum(value * value for value in vector))
        # 全零向量没有方向（模型异常 / 空文本），不能拿来算相似度
        vectors.append([value / norm for value in vector] if norm > 0 else None)
    return vectors


def _cosine(left: list[float], right: list[float]) -> float:
    """两个已归一化向量的余弦相似度。"""
    return sum(x * y for x, y in zip(left, right))


def _depth_scores(values: list[float], window: int) -> list[float]:
    """每个位置的「邻域落差」：两侧邻域里最高的相似度比它高多少（取平均）。

    语义切换的形态是「两边都高、中间塌下去」，落差大；而一段本来就都低的地方
    （没有明显话题结构）落差接近 0，不会因为「绝对相似度最低」被误选成断点。

    这里不用移动平均：平均会把尖谷抹成一个平台，最小值的**位置**会挪到隔壁去
    ——实测 0.036 的深谷被抹成和邻居一样的 0.17，断点整整偏了一段。
    """
    if not values:
        return []
    scores: list[float] = []
    for index, value in enumerate(values):
        peaks: list[float] = []
        left = values[max(0, index - window) : index]
        right = values[index + 1 : index + 1 + window]
        if left:
            peaks.append(max(left))
        if right:
            peaks.append(max(right))
        if not peaks:
            scores.append(0.0)
            continue
        # 邻域比它低（说明这里是局部高点）时贡献 0，不产生负分
        scores.append(sum(max(0.0, peak - value) for peak in peaks) / len(peaks))
    return scores


def _hard_segments(blocks: list[_Block]) -> list[tuple[int, int]]:
    """标题与换节把文档切成互不相干的区间 [lo, hi)，软边界只在区间内部找。"""
    segments: list[tuple[int, int]] = []
    lo: Optional[int] = None
    section = ""
    for index, block in enumerate(blocks):
        if block.heading_level:
            if lo is not None:
                segments.append((lo, index))
                lo = None
            section = block.section
            continue
        if lo is None:
            lo, section = index, block.section
        elif block.section != section:
            segments.append((lo, index))
            lo, section = index, block.section
    if lo is not None:
        segments.append((lo, len(blocks)))
    return segments


def _adopt_boundaries(
    blocks: list[_Block], target: int, candidates: dict[int, tuple[float, float]]
) -> set[int]:
    """按目标块长采纳软边界，返回要断开的位置（block 下标）。

    candidates 是「位置 -> (邻域落差, 原始相似度)」。排序口径是「落差大的优先」，
    落差相同时取相似度更低的（整段都平淡时，总得挑一个相对最弱的地方断），
    再相同就按位置——保证结果确定、可复现。

    自顶向下：区间超过目标长度就从它内部挑最好的候选切开，两侧各自继续；一个候选
    都不满足「两侧都不短于最小块长」就放弃这一段——宁可不切，也不要切出一堆碎片。
    超长的部分交给外层的最大字数上限和 `_split_long` 兜底。

    用工作栈而不是递归：切点数量随文档长度增长，长文档递归会撞上深度上限。
    区间之间互不相交，谁先处理不影响结果。
    """
    min_chunk = max(0, settings.SEMANTIC_CHUNK_MIN_CHUNK_CHARS)
    prefix = [0] * (len(blocks) + 1)
    for index, block in enumerate(blocks):
        prefix[index + 1] = prefix[index] + len(block.text)

    def length(lo: int, hi: int) -> int:
        return prefix[hi] - prefix[lo]

    adopted: set[int] = set()
    stack = list(_hard_segments(blocks))
    while stack:
        lo, hi = stack.pop()
        if length(lo, hi) <= target:
            continue
        inside = sorted(
            (-depth, similarity, position)
            for position, (depth, similarity) in candidates.items()
            if lo < position < hi
        )
        for _, _, position in inside:
            if length(lo, position) < min_chunk or length(position, hi) < min_chunk:
                continue
            adopted.add(position)
            stack.append((lo, position))
            stack.append((position, hi))
            break
    return adopted


def _semantic_boundaries(
    blocks: list[_Block], options: ChunkOptions, embedder: Embedder
) -> Optional[set[int]]:
    """算出软边界（block 下标）；算不出来返回 None，由调用方回落结构切分。

    这里只回答「哪里语义落差大」。标题与换节是调用方的硬边界，不在这里重复处理，
    也不会给出跨越它们的断点。
    """
    limit = max(1, options.max_chars)
    target = max(1, int(limit * SENSITIVITY_FILL[options.sensitivity]))
    units = _semantic_units(blocks, settings.SEMANTIC_CHUNK_MIN_UNIT_CHARS)
    indexes = [index for index, unit in enumerate(units) if not unit.atomic]
    texts = [units[index].text for index in indexes]
    if len(texts) < 2:
        # 正文只有一块，没有可比较的相邻对
        return set()

    try:
        raw = embedder(texts)
    except Exception as exc:  # 向量服务抖动不该让整篇文档导入失败
        log.warning("语义边界分析失败，回落结构切分：%s", exc)
        return None

    vectors = _normalized_vectors(raw, len(texts))
    if vectors is None:
        log.warning("语义边界拿到的向量不可用（条数或维度不符），回落结构切分")
        return None

    positions: list[int] = []
    similarities: list[float] = []
    for step in range(len(indexes) - 1):
        left = units[indexes[step]]
        right = units[indexes[step + 1]]
        # 跨节不比较：那里本来就有硬边界
        if left.section != right.section:
            continue
        left_vector, right_vector = vectors[step], vectors[step + 1]
        if left_vector is None or right_vector is None:
            continue
        positions.append(right.start)
        similarities.append(_cosine(left_vector, right_vector))

    if not similarities:
        return set()

    depths = _depth_scores(similarities, _SIM_NEIGHBOR_WINDOW)
    candidates = {
        position: (depth, similarity)
        for position, depth, similarity in zip(positions, depths, similarities)
    }
    adopted = _adopt_boundaries(blocks, target, candidates)
    log.info(
        "语义边界分析：单元 %d 个、可比相邻对 %d 处、采纳断点 %d 处（目标块长 %d 字）",
        len(texts),
        len(similarities),
        len(adopted),
        target,
    )
    return adopted


def _semantic_chunks(
    blocks: list[_Block],
    options: ChunkOptions,
    embedder: Optional[Embedder] = None,
) -> list[tuple[str, str]]:
    """语义切分，返回 [(正文, 标题路径)]。

    三层分工：标题与换节是硬边界（必断），向量给出软边界（该断），
    灵敏度换算出的目标块长决定要不要采纳（断成多大）。
    没有向量可用时回落 `_pack_by_size`，也就是引入向量之前的老行为。
    """
    limit = max(1, options.max_chars)
    target = max(1, int(limit * SENSITIVITY_FILL[options.sensitivity]))
    boundaries = (
        _semantic_boundaries(blocks, options, embedder) if embedder is not None else None
    )
    if boundaries is None:
        log.debug("没有可用的语义边界（未接向量或计算失败），按结构打包")
        return _pack_by_size(blocks, limit, target)
    return _pack_by_boundary(blocks, limit, boundaries)


def _pack_by_size(
    blocks: list[_Block], limit: int, target: int
) -> list[tuple[str, str]]:
    """按结构打包：攒到目标字数就收一块，遇到标题先收。向量不可用时的兜底。

    低灵敏度时目标就是最大字数，块最大、上下文最全。
    """
    chunks: list[tuple[str, str]] = []
    buffer: list[str] = []
    section = ""
    size = 0

    def flush() -> None:
        nonlocal size
        text = "\n\n".join(buffer).strip()
        buffer.clear()
        size = 0
        if text:
            chunks.append((text, section))

    for block in blocks:
        # 标题块：先收上一块，再把标题本身作为下一块的开头（带着标题走，语义更完整）
        if block.heading_level:
            flush()
            section = block.section
            buffer.append(block.text)
            size = len(block.text)
            continue

        if block.section != section:
            flush()
            section = block.section

        # 用 _split_block：超长的表格/代码块优先按结构切（表头重复、围栏闭合），
        # 而不是按字数腰斩
        for piece in _split_block(block, limit):
            if size and size + len(piece) > target:
                flush()
                section = block.section
            buffer.append(piece)
            size += len(piece)
            if size >= target:
                flush()
                section = block.section

    flush()
    # 只剩一个标题、没有正文的块没有检索价值，丢掉
    return [(text, section) for text, section in chunks if _has_body(text)]


def _pack_by_boundary(
    blocks: list[_Block], limit: int, boundaries: set[int]
) -> list[tuple[str, str]]:
    """按边界打包：只在硬边界与采纳的软边界处断开。

    与 `_pack_by_size` 的区别就在这里——不再「攒够字数就收块」。块在哪断由语义决定，
    字数只保留一个上限：真的塞不下才断，避免破掉 `max_chars` 这个不许破的约束。
    """
    chunks: list[tuple[str, str]] = []
    buffer: list[str] = []
    section = ""
    size = 0

    def flush() -> None:
        nonlocal size
        text = "\n\n".join(buffer).strip()
        buffer.clear()
        size = 0
        if text:
            chunks.append((text, section))

    for index, block in enumerate(blocks):
        # 标题块：硬边界，先收上一块，再把标题本身作为下一块的开头
        if block.heading_level:
            flush()
            section = block.section
            buffer.append(block.text)
            size = len(block.text)
            continue

        # 软边界（语义落差大）与换节（硬边界）都在这里断开
        if index in boundaries or block.section != section:
            flush()
            section = block.section

        for piece in _split_block(block, limit):
            if size and size + len(piece) > limit:
                flush()
                section = block.section
            buffer.append(piece)
            size += len(piece)

    flush()
    # 只剩一个标题、没有正文的块没有检索价值，丢掉
    return [(text, section) for text, section in chunks if _has_body(text)]


def _has_body(text: str) -> bool:
    """这一块除了标题行以外还有别的内容吗。"""
    lines = [line for line in text.splitlines() if line.strip()]
    return any(not _HEADING_RE.match(line.strip()) for line in lines)


def _fixed_chunks(blocks: list[_Block], options: ChunkOptions) -> list[tuple[str, str]]:
    """固定长度切分：定长滑窗 + 重叠字数。

    与「无脑按字数切」的两点区别，都是为了让切出来的块真的能用：

    1. **不腰斩结构块**：表格与代码块先切成自描述片段（表头重复、围栏闭合），
       再把切点从这些片段内部挪开——不该出现「只有数据行、没有列名」的块。
    2. **切点不劈句子**：句末标点（含 ASCII 句点）优先，其次行尾，都没有才硬切。

    `segment_length` 是上限：为了避开句子与结构块，实际块长常常略短。

    关于章节：这里**不按标题硬断**，块可以横跨两节（这是「固定长度」这个选择的固有
    代价：不付向量化的钱，也就不看内容像不像一件事）。但 `section` 取的是**块内占比
    最大的那一节**，而不是块起点所在的那节——后者会让「在文档的哪一节」指错节。
    实测过按标题硬断的版本：标题密集的文档里分段长度会彻底失效（seg=120 与 seg=512
    切出来一模一样），所以没采用。要严格「一节一块、不跨节」，用智能语义切分。
    """
    length = max(1, options.segment_length)
    overlap = _clamp_overlap(options.overlap_chars, length)
    if overlap != options.overlap_chars:
        log.warning(
            "重叠字数 %s 超过分段长度 %s 的一半，按 %s 处理",
            options.overlap_chars,
            length,
            overlap,
        )

    pieces: list[str] = []
    spans: list[tuple[int, int, str]] = []
    protected: list[tuple[int, int]] = []
    headings: list[tuple[int, int]] = []
    cursor = 0
    for block in blocks:
        # 表格 / 代码块：超长时先按结构切成自描述片段，并把这些片段的区间保护起来
        if _block_kind(block) != "text" and len(block.text) > length:
            for piece in _split_block(block, length):
                pieces.append(piece)
                spans.append((cursor, cursor + len(piece), block.section))
                protected.append((cursor, cursor + len(piece)))
                cursor += len(piece) + 2  # "\n\n"
            continue
        pieces.append(block.text)
        spans.append((cursor, cursor + len(block.text), block.section))
        if block.heading_level:
            headings.append((cursor, cursor + len(block.text)))
        cursor += len(block.text) + 2

    body = "\n\n".join(pieces)
    total = len(body)

    def dominant_section(lo: int, hi: int) -> str:
        """块内占比最大的那一节。并列时取前面那一节（顺序确定，结果可复现）。"""
        tally: dict[str, int] = {}
        for span_lo, span_hi, section in spans:
            if span_lo >= hi:
                break
            if span_hi <= lo:
                continue
            tally[section] = tally.get(section, 0) + (min(hi, span_hi) - max(lo, span_lo))
        best, best_size = "", -1
        for section, size in tally.items():
            if size > best_size:
                best, best_size = section, size
        return best

    def keep_out_of_protected(cut: int, start: int) -> int:
        """保证切点不落在受保护片段内部。

        片段不在块首 → 退到片段起点，让整段表格/代码完整地留给下一块；
        片段正好从块首开始 → 没法往回退，就把切点推到片段末尾，让它完整地留在这一块里
        （片段本身 ≤ 分段长度，所以这么做不会破上限）。
        """
        for lo, hi in protected:
            if lo < cut < hi:
                return lo if lo > start else hi
        return cut

    def keep_heading_with_its_body(cut: int, start: int) -> int:
        """别让块正好断在一个标题后面——标题要跟着它下面那一节走。

        否则前一节的末尾会孤零零挂一个「## 3.2 方案对比」，既污染那一块的语义，
        又让这个标题在检索时把不该命中的块顶上来。
        切点通常落在标题后的换行处（hi+1 / hi+2，见 `_cut_point` 认换行为句末），
        所以判定要把标题后面那两个换行也一起算进来。
        """
        for lo, hi in headings:
            if lo > start and hi <= cut <= hi + 2:
                return lo
        return cut

    chunks: list[tuple[str, str]] = []
    start = 0
    while start < total:
        cut = start + _cut_point(body[start:], length)
        cut = keep_out_of_protected(cut, start)
        cut = keep_heading_with_its_body(cut, start)
        text = body[start:cut].strip()
        if text:
            chunks.append((text, dominant_section(start, cut)))
        if cut >= total:
            break
        # 回退 overlap 个字符做重叠，同时保证至少前进一个字符
        start = max(cut - overlap, start + 1)
    return chunks


def chunk_markdown(
    markdown: str,
    options: ChunkOptions,
    *,
    embedder: Optional[Embedder] = None,
) -> list[TextChunk]:
    """按指定策略把 Markdown 正文切成块。

    embedder 只在语义切分下用到：给了就拿它算语义边界，不给（或它抛异常）就按结构切。
    它是注入进来的，本模块因此仍然只依赖标准库——向量客户端由调用方提供。
    `fixed` 策略完全不碰 embedder。
    """
    if not markdown or not markdown.strip():
        return []

    blocks = split_blocks(markdown)
    if not blocks:
        return []

    if options.strategy == STRATEGY_FIXED:
        pairs = _fixed_chunks(blocks, options)
    else:
        pairs = _semantic_chunks(blocks, options, embedder)

    min_chars = max(0, settings.DOCUMENT_CHUNK_MIN_CHARS)
    chunks: list[TextChunk] = []
    # 攒着的「过短块」：等下一块并进来，而不是丢掉
    pending: Optional[tuple[str, str]] = None

    def emit(text: str, section: str) -> None:
        chunks.append(TextChunk(index=len(chunks), text=text, section=section))

    for text, section in pairs:
        body = text.strip()
        if not body:
            continue
        # 只有标题行、没有正文的块没有检索价值，丢掉。
        # 这里用结构性判断（有没有正文）而不是「字数小于 N 就丢」——短不等于噪声，
        # 按字数丢会把「## 术语 / API：应用接口」这种短小节连同结尾的短段一起丢掉。
        if not _has_body(body):
            continue
        if pending is not None:
            body = f"{pending[0]}\n\n{body}"
            section = pending[1]
            pending = None
        if len(body) < min_chars:
            pending = (body, section)
            continue
        emit(body, section)

    if pending is not None:
        # 结尾那一小段是真实内容，宁可并进上一块（最多多 min_chars-1 个字），
        # 也不要把文档结尾丢掉
        if chunks:
            last = chunks[-1]
            chunks[-1] = TextChunk(
                index=last.index,
                text=f"{last.text}\n\n{pending[0]}",
                section=last.section,
            )
        else:
            emit(pending[0], pending[1])

    log.info(
        "文档分块完成：策略=%s 块=%d 参数=%s",
        options.strategy,
        len(chunks),
        _describe_options(options),
    )
    return chunks


def _describe_options(options: ChunkOptions) -> str:
    """日志里的参数描述：只说这个策略真正用到的那几项。

    以前无论什么策略都打「最大字数=… 分段=… 重叠=… 灵敏度=…」，
    固定长度那一档里的「最大字数」其实完全不起作用，日志会误导排查的人。
    """
    if options.strategy == STRATEGY_FIXED:
        return f"分段={options.segment_length} 重叠={options.overlap_chars}"
    return (
        f"最大字数={options.max_chars} 灵敏度={options.sensitivity} "
        f"分段={options.segment_length} 重叠={options.overlap_chars}"
    )
