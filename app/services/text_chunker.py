"""
文档正文的分块：把解析出来的 Markdown 切成适合向量化的块。

音视频走时间轴分块（见 `transcript_chunker`），文档走这里。策略与参数都来自导入
向导「索引策略」那一步：

- `semantic` 语义切分：按 Markdown 结构（标题 / 段落 / 表格 / 代码块）切，
  再按语义灵敏度把相邻块打包到最大字数以内。灵敏度越高块越小、语义边界越干净。
- `fixed` 固定长度切分：按分段长度定长切，相邻块重叠指定字数。
- `qa` 问答对切分：按问答标记把「一问一答」聚成一块，找不到标记时回落语义切分。

每块都记住它所属的标题路径（section），检索命中后能显示「在文档的哪一节」。
刻意只依赖标准库，好让不碰 docling 的模块也能引用。
"""
import logging
import re
from dataclasses import dataclass

from app.core.config import settings

log = logging.getLogger(__name__)

STRATEGY_SEMANTIC = "semantic"
STRATEGY_FIXED = "fixed"
STRATEGY_QA = "qa"
# 音视频专用，文档侧收到就回落语义切分
STRATEGY_TIMELINE = "timeline"
STRATEGIES = (STRATEGY_SEMANTIC, STRATEGY_FIXED, STRATEGY_QA)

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

QA_MODE_AUTO = "auto"
QA_MODE_MARKER = "marker"
QA_MODE_DIALOGUE = "dialogue"

# 句子结束符：切长块时优先在这些位置断开，别把一句话劈成两半
_SENTENCE_END = "。！？；!?;\n"

# Markdown 图片：`![alt](path)`。路径对检索没有意义，只留 alt 文字
_IMAGE_RE = re.compile(r"!\[(?P<alt>[^\]]*)\]\([^)]*\)")
# docling 自动生成的图片名（picture_1 之类），当成没有 alt
_AUTO_ALT_RE = re.compile(r"^(picture|image|figure)[_\-]?\d*$", re.I)
# ATX 标题：`## 标题`
_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<title>.+?)\s*#*$")
# 代码块围栏
_FENCE_RE = re.compile(r"^\s*(```|~~~)")

# 问答起始行。auto 认下面全部，marker 只认显式标记，dialogue 只认「说话人：」
_QA_MARKER_RE = re.compile(
    r"^\s*(?:[#>*\-\d.）)\s]*)"  # 允许挂在标题 / 列表 / 引用下
    r"(?:Q\d*\s*[:：.]|问\s*\d*\s*[:：.]|问题\s*\d*\s*[:：.]|FAQ\s*\d*\s*[:：.])",
    re.I,
)
_QA_DIALOGUE_RE = re.compile(r"^\s*(?:[*_>\-\s]*)(?P<who>[^\s:：]{1,20})\s*[:：]\s*\S")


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
    # qa：问答识别模式
    qa_mode: str = QA_MODE_AUTO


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
    overlapChars / semanticSensitivity / qaMode），取不到就用 settings 的默认值。
    """
    sensitivity = str(config.get("semanticSensitivity") or "").strip().lower()
    if sensitivity not in SENSITIVITY_FILL:
        sensitivity = SENSITIVITY_MEDIUM
    qa_mode = str(config.get("qaMode") or "").strip().lower()
    if qa_mode not in (QA_MODE_AUTO, QA_MODE_MARKER, QA_MODE_DIALOGUE):
        qa_mode = QA_MODE_AUTO

    overlap = _positive_int(
        config.get("overlapChars"), settings.DOCUMENT_CHUNK_OVERLAP_CHARS, minimum=0
    )
    segment = _positive_int(
        config.get("segmentLength"), settings.DOCUMENT_CHUNK_SEGMENT_LENGTH
    )
    if overlap >= segment:
        log.warning("重叠字数 %s 不小于分段长度 %s，按 %s 处理", overlap, segment, segment // 4)
        overlap = segment // 4

    return ChunkOptions(
        strategy=normalize_strategy(config.get("chunkStrategy")),
        max_chars=_positive_int(
            config.get("maxChunkSize"), settings.DOCUMENT_CHUNK_MAX_CHARS
        ),
        segment_length=segment,
        overlap_chars=overlap,
        sensitivity=sensitivity,
        qa_mode=qa_mode,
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


def _cut_point(text: str, limit: int) -> int:
    """在 limit 附近找一个不劈开句子的切点，返回切到哪个下标（不含）。

    先往回找句末标点，再退一步找空白；都找不到（一长串没有标点的文本）就硬切。
    回看窗口取 limit 的三成，太大会让块长度参差不齐。
    """
    if len(text) <= limit:
        return len(text)
    window = max(1, limit // 3)
    for index in range(limit, limit - window, -1):
        if text[index - 1] in _SENTENCE_END:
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


def _semantic_chunks(blocks: list[_Block], options: ChunkOptions) -> list[tuple[str, str]]:
    """语义切分：按结构块打包，返回 [(正文, 标题路径)]。

    打包到「目标字数」就收一块（目标由语义灵敏度决定），遇到标题一律先收上一块——
    标题是最可靠的语义边界。低灵敏度时目标就是最大字数，块最大、上下文最全。
    """
    limit = max(1, options.max_chars)
    target = max(1, int(limit * SENSITIVITY_FILL[options.sensitivity]))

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

        for piece in _split_long(block.text, limit):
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


def _has_body(text: str) -> bool:
    """这一块除了标题行以外还有别的内容吗。"""
    lines = [line for line in text.splitlines() if line.strip()]
    return any(not _HEADING_RE.match(line.strip()) for line in lines)


def _fixed_chunks(blocks: list[_Block], options: ChunkOptions) -> list[tuple[str, str]]:
    """固定长度切分：定长滑窗 + 重叠字数。

    正文按块顺序拼起来再切，切点仍然避开句子中间（见 `_cut_point`）；
    每块的标题路径取「这块起点落在哪个块里」的那个标题。
    """
    length = max(1, options.segment_length)
    # 重叠最多占分段长度的一半：再大的话每块只往前挪一点点，
    # 一篇几百字的文档能切出上百块，向量化的调用量和库里的冗余都会失控
    overlap = max(0, min(options.overlap_chars, length // 2))
    if overlap < options.overlap_chars:
        log.warning(
            "重叠字数 %s 超过分段长度 %s 的一半，按 %s 处理",
            options.overlap_chars,
            length,
            overlap,
        )

    # 拼正文的同时记下每个位置属于哪个标题路径
    pieces: list[str] = []
    marks: list[tuple[int, str]] = []
    cursor = 0
    for block in blocks:
        marks.append((cursor, block.section))
        pieces.append(block.text)
        cursor += len(block.text) + 2  # "\n\n"
    body = "\n\n".join(pieces)

    def section_at(position: int) -> str:
        current = ""
        for start, section in marks:
            if start > position:
                break
            current = section
        return current

    chunks: list[tuple[str, str]] = []
    start = 0
    total = len(body)
    while start < total:
        cut = start + _cut_point(body[start:], length)
        text = body[start:cut].strip()
        if text:
            chunks.append((text, section_at(start)))
        if cut >= total:
            break
        # 回退 overlap 个字符做重叠，同时保证至少前进一个字符
        start = max(cut - overlap, start + 1)
    return chunks


def _qa_starts(lines: list[str], mode: str) -> list[int]:
    """找出问答块的起始行号。"""
    starts: list[int] = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        hit = False
        if mode in (QA_MODE_AUTO, QA_MODE_MARKER):
            hit = bool(_QA_MARKER_RE.match(line))
        if not hit and mode in (QA_MODE_AUTO, QA_MODE_DIALOGUE):
            # 对话式：「张三：……」这样的轮次起点。表格行和标题不算
            stripped = line.strip()
            hit = bool(
                not stripped.startswith(("|", "#"))
                and _QA_DIALOGUE_RE.match(line)
            )
        if hit:
            starts.append(index)
    return starts


def _line_sections(lines: list[str]) -> list[str]:
    """逐行算出「这一行属于哪个标题路径」，给问答块标 section 用。"""
    sections: list[str] = []
    stack: list[tuple[int, str]] = []
    for line in lines:
        heading = _HEADING_RE.match(line.strip())
        if heading:
            level = len(heading.group("hashes"))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading.group("title").strip()))
        sections.append(_section_path(stack))
    return sections


def _pack_units(units: list[tuple[str, str]], limit: int) -> list[tuple[str, str]]:
    """把问答单元打包成块：短于最小字数的先并到一起，超长的再切开。

    对话式问答一轮往往只有几个字（「两周。」），单独成块检索不到东西；
    并成「一问一答」才是有意义的检索单位。尾巴不足最小字数也不丢——
    那是真实内容，不是解析噪声。
    """
    min_chars = max(0, settings.DOCUMENT_CHUNK_MIN_CHARS)
    chunks: list[tuple[str, str]] = []
    buffer: list[str] = []
    section = ""

    def flush() -> None:
        if not buffer:
            return
        joined = "\n".join(buffer).strip()
        buffer.clear()
        for piece in _split_long(joined, limit):
            chunks.append((piece, section))

    for text, unit_section in units:
        if not buffer:
            section = unit_section
        buffer.append(text)
        if len("\n".join(buffer)) >= min_chars:
            flush()
    if buffer:
        tail = "\n".join(buffer).strip()
        # 并进上一块，除非会超长
        if chunks and len(chunks[-1][0]) + len(tail) + 1 <= limit:
            prev_text, prev_section = chunks[-1]
            chunks[-1] = (f"{prev_text}\n{tail}", prev_section)
            buffer.clear()
        else:
            flush()
    return chunks


def _qa_chunks(
    markdown: str, blocks: list[_Block], options: ChunkOptions
) -> list[tuple[str, str]]:
    """问答对切分：从一个问题起到下一个问题前，算一块。

    识别不到问答结构时回落语义切分——总比把整篇塞成一块好。
    超过最大字数的问答对再按句子切开，避免一个超长回答撑爆一块。
    """
    lines = [_clean_line(line) for line in markdown.splitlines()]
    starts = _qa_starts(lines, options.qa_mode)
    if not starts:
        log.info("没识别到问答结构（模式=%s），回落语义切分", options.qa_mode)
        return _semantic_chunks(blocks, options)

    sections = _line_sections(lines)
    # 每个问题起点到下一个起点之间就是一对问答
    bounds = starts + [len(lines)]
    units: list[tuple[str, str]] = []
    for begin, end in zip(bounds, bounds[1:]):
        text = "\n".join(lines[begin:end]).strip()
        if text:
            units.append((text, sections[begin]))

    chunks = _pack_units(units, max(1, options.max_chars))
    log.info("问答对切分：识别到 %d 个问答起点 -> %d 块", len(starts), len(chunks))
    return chunks


def chunk_markdown(markdown: str, options: ChunkOptions) -> list[TextChunk]:
    """按指定策略把 Markdown 正文切成块。"""
    if not markdown or not markdown.strip():
        return []

    blocks = split_blocks(markdown)
    if not blocks:
        return []

    if options.strategy == STRATEGY_FIXED:
        pairs = _fixed_chunks(blocks, options)
    elif options.strategy == STRATEGY_QA:
        pairs = _qa_chunks(markdown, blocks, options)
    else:
        pairs = _semantic_chunks(blocks, options)

    min_chars = max(0, settings.DOCUMENT_CHUNK_MIN_CHARS)
    chunks: list[TextChunk] = []
    for text, section in pairs:
        body = text.strip()
        # 太短的块（页码、孤立符号）没有检索价值，丢掉；但只有一块时保底留下。
        # 问答对切分不过这道闸门——它的块是按问答单元打包的，短也是完整的一问一答
        if (
            options.strategy != STRATEGY_QA
            and len(body) < min_chars
            and len(pairs) > 1
        ):
            continue
        chunks.append(TextChunk(index=len(chunks), text=body, section=section))

    log.info(
        "文档分块完成：策略=%s 块=%d 参数=(最大字数=%s 分段=%s 重叠=%s 灵敏度=%s 问答=%s)",
        options.strategy,
        len(chunks),
        options.max_chars,
        options.segment_length,
        options.overlap_chars,
        options.sensitivity,
        options.qa_mode,
    )
    return chunks
