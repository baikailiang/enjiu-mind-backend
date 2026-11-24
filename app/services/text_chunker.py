"""
文档正文的分块：把解析出来的 Markdown 切成适合向量化的块。

策略由文档画像自动决定，也允许用户强制指定：

- `auto`：按表格占比、正文字数自动选择 `structure` 或 `semantic`；
- `structure`：标题、换节是硬边界；表格走表格专用切分；正文按结构打包；
- `semantic`：在结构切分的基础上，额外用向量找正文的语义断点。

表格始终使用表格专用切分，不会因为选了 `semantic` 就按普通文本硬切：

- 先压缩 docling 留下的列对齐空格；
- 表头能塞进预算就重复表头按行切；
- 表头过宽或单行超长时，把每行转成「列名：值」的自描述文本。

每块都记住它所属的标题路径（section），检索命中后能显示「在文档的哪一节」。
刻意只依赖标准库，好让不碰 docling 的模块也能引用——语义切分用的向量接口
是**注入**进来的（见 `plan_chunks` 的 embedder 形参），这里不 import 向量客户端。
"""
import logging
import math
import re
from dataclasses import asdict, dataclass, field, replace
from typing import Callable, Optional, Sequence

from app.core.config import settings

log = logging.getLogger(__name__)

STRATEGY_AUTO = "auto"
STRATEGY_SEMANTIC = "semantic"
STRATEGY_STRUCTURE = "structure"
# 音视频专用，文档侧收到就按 auto 处理
STRATEGY_TIMELINE = "timeline"
STRATEGIES = (STRATEGY_AUTO, STRATEGY_SEMANTIC, STRATEGY_STRUCTURE)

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

# 加粗独占一行，例如 `**（一）课程体系结构图**`
_BOLD_ONLY_RE = re.compile(r"^\*\*(.+?)\*\*$")
# 行内加粗小标题 + 同一行的正文：`**（二）专业论证阶段** 在充分调研…`
_INLINE_BOLD_HEADING_RE = re.compile(
    r"^\*\*(?P<title>[^*]+?)\*\*\s+(?P<rest>\S.*)$"
)
# 中文编号标题：`一、` / `（一）`
_CN_CHAPTER_RE = re.compile(r"^[一二三四五六七八九十百]+、")
_CN_SECTION_RE = re.compile(r"^[（(][一二三四五六七八九十百]+[）)]")
# 阿拉伯编号标题：`1.` / `2.1` / `1、`；必须带分隔符，避免把年份当标题
_NUM_HEADING_RE = re.compile(r"^(\d+(?:\.\d+){0,2})(?:[、.．]\s*|\s+)\S")
# 目录行：以制表符 / 点线连接页码，例如 `一、专业名称及代码\t1`
_TOC_TAB_RE = re.compile(r"\t\s*\d+\s*$")
_TOC_DOTS_RE = re.compile(r"(?:\.{3,}|…{2,})\s*\d+\s*$")
# 表格标题：`表3 ...` / `图表3-...` / `图 1 ...`
_CAPTION_RE = re.compile(r"^(?:\*\*)?(?:表|图表|图)\s*[0-9一二三四五六七八九十]+[\s\-—:：]")
# 封面日期：2026年4月 / 2026-04 / 2026/04/01
_FRONT_DATE_RE = re.compile(
    r"20\d{2}\s*年\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?|20\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?"
)


@dataclass(frozen=True)
class ChunkOptions:
    """一次文档分块的可调项，全部来自导入向导「索引策略」那一步。"""

    strategy: str = STRATEGY_AUTO
    # 正文块的最大字数
    max_chars: int = 512
    # 表格块的最大字数；0 表示用服务端默认值
    table_max_chars: int = 0
    # semantic：语义灵敏度
    sensitivity: str = SENSITIVITY_MEDIUM
    # 这几项是否由调用方显式指定。auto 策略下，未显式指定的参数
    # 会按文档画像自动调整；显式传了就尊重调用方。
    max_chars_explicit: bool = False
    table_max_chars_explicit: bool = False
    sensitivity_explicit: bool = False

    def __post_init__(self) -> None:
        # 直接构造 ChunkOptions 的调用方（脚本 / 测试 / 旧代码）可能传旧策略名
        # 或不传表格预算：这里统一归一化，避免下游把 "fixed" 当未知分支、
        # 把「没有预算」当成 0 字上限。
        object.__setattr__(self, "strategy", normalize_strategy(self.strategy))
        if self.table_max_chars <= 0:
            object.__setattr__(
                self,
                "table_max_chars",
                max(self.max_chars, settings.DOCUMENT_TABLE_CHUNK_MAX_CHARS),
            )


@dataclass(frozen=True)
class TextChunk:
    """切出来的一块，就是向量库里的一条记录。"""

    index: int
    text: str
    # 所属标题路径，形如「第 3 章 > 3.2 传动方案」；没有标题时为空串
    section: str = ""
    # text / table
    kind: str = "text"
    # 表格块是否自带表头（行自描述也算 true）
    header_complete: bool = True
    # 字符数近似，供前端展示与长度校验；不依赖具体模型的分词器
    token_count: int = 0
    # 父块正文：表格块是整张表，正文块是所在小节；检索命中子块后展开给模型
    parent_text: str = ""


@dataclass
class DocumentProfile:
    """切分前的文档画像，用于自动选策略并向用户解释原因。"""

    total_chars: int = 0
    prose_chars: int = 0
    table_chars: int = 0
    noise_chars: int = 0
    block_count: int = 0
    heading_count: int = 0
    table_count: int = 0
    text_unit_count: int = 0
    # 自动定预算用：最宽一行的字符数、最大列数、正文分析单元的平均长度
    max_table_row_chars: int = 0
    max_table_columns: int = 0
    avg_text_unit_chars: float = 0.0

    @property
    def table_ratio(self) -> float:
        return self.table_chars / self.total_chars if self.total_chars else 0.0

    @property
    def prose_ratio(self) -> float:
        return self.prose_chars / self.total_chars if self.total_chars else 0.0

    def to_dict(self) -> dict:
        data = asdict(self)
        data["table_ratio"] = round(self.table_ratio, 4)
        data["prose_ratio"] = round(self.prose_ratio, 4)
        data["avg_text_unit_chars"] = round(self.avg_text_unit_chars, 1)
        return data


@dataclass
class ChunkQuality:
    """一次切分的质量摘要，落进任务结果供前端展示。"""

    requested_strategy: str
    resolved_strategy: str
    semantic_used: bool = False
    semantic_fallback_reason: Optional[str] = None
    # 自动策略是否调整过块大小 / 灵敏度，以及调整原因
    auto_tuned: bool = False
    auto_reason: Optional[str] = None
    effective_max_chars: int = 0
    effective_table_max_chars: int = 0
    effective_sensitivity: str = SENSITIVITY_MEDIUM
    chunk_count: int = 0
    total_chars: int = 0
    table_chunks: int = 0
    table_chunks_with_header: int = 0
    oversize_chunks: int = 0
    empty_chunks: int = 0
    profile: DocumentProfile = field(default_factory=DocumentProfile)
    warnings: list[str] = field(default_factory=list)

    @property
    def header_complete_ratio(self) -> float:
        if not self.table_chunks:
            return 1.0
        return self.table_chunks_with_header / self.table_chunks

    def to_dict(self) -> dict:
        return {
            "requested_strategy": self.requested_strategy,
            "resolved_strategy": self.resolved_strategy,
            "semantic_used": self.semantic_used,
            "semantic_fallback_reason": self.semantic_fallback_reason,
            "auto_tuned": self.auto_tuned,
            "auto_reason": self.auto_reason,
            "effective_max_chars": self.effective_max_chars,
            "effective_table_max_chars": self.effective_table_max_chars,
            "effective_sensitivity": self.effective_sensitivity,
            "chunk_count": self.chunk_count,
            "total_chars": self.total_chars,
            "table_chunks": self.table_chunks,
            "table_chunks_with_header": self.table_chunks_with_header,
            "header_complete_ratio": round(self.header_complete_ratio, 4),
            "oversize_chunks": self.oversize_chunks,
            "empty_chunks": self.empty_chunks,
            "profile": self.profile.to_dict(),
            "warnings": list(self.warnings),
        }


@dataclass
class ChunkPlan:
    """切分结果 + 文档画像 + 质量报告。"""

    chunks: list[TextChunk]
    strategy: str
    requested_strategy: str
    profile: DocumentProfile
    quality: ChunkQuality


def _positive_int(value: object, default: int, *, minimum: int = 1) -> int:
    """把配置值转成正整数，脏数据回落默认值。"""
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number >= minimum else default


def normalize_strategy(value: object) -> str:
    """归一化切分策略。timeline 是音视频专用，文档侧按 auto 处理。"""
    key = str(value or "").strip().lower()
    if key in STRATEGIES:
        return key
    if key == STRATEGY_TIMELINE:
        log.info("文档收到 timeline 切分策略（音视频专用），按 auto 处理")
    return STRATEGY_AUTO


def options_from_config(config: dict) -> ChunkOptions:
    """从向导传下来的 config 里取出分块参数。

    这几项在表单里是平铺的（chunkStrategy / maxChunkSize / tableChunkSize /
    semanticSensitivity），取不到就用 settings 的默认值。
    """
    sensitivity = str(config.get("semanticSensitivity") or "").strip().lower()
    if sensitivity not in SENSITIVITY_FILL:
        sensitivity = SENSITIVITY_MEDIUM

    max_chars = _positive_int(
        config.get("maxChunkSize"), settings.DOCUMENT_CHUNK_MAX_CHARS
    )
    table_max = _positive_int(
        config.get("tableChunkSize"), settings.DOCUMENT_TABLE_CHUNK_MAX_CHARS
    )
    return ChunkOptions(
        strategy=normalize_strategy(config.get("chunkStrategy")),
        max_chars=max_chars,
        # 表格块预算不能比正文还小，否则宽表会被切得更碎
        table_max_chars=max(max_chars, table_max),
        sensitivity=sensitivity,
        max_chars_explicit="maxChunkSize" in config,
        table_max_chars_explicit="tableChunkSize" in config,
        sensitivity_explicit="semanticSensitivity" in config,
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


def _is_toc_line(line: str) -> bool:
    """目录行：右侧用制表符或点线接页码。这类行不该进标题树，也不该进索引。

    目录条目经常是加粗的（`**（一）职业面向\\t1**`），页码后面还跟着 `**`；
    判断前先去掉首尾的加粗标记，否则会把整条目录提升成标题。
    """
    text = line.strip().strip("*").strip()
    if not text:
        return False
    return bool(_TOC_TAB_RE.search(text) or _TOC_DOTS_RE.search(text))


def _promote_heading(line: str) -> Optional[tuple[int, str]]:
    """把文档里的编号短行提升为标题。

    docling 只把真正的样式标题导出成 `##`，大量「（一）」「1.」小节只是加粗正文。
    这些行如果不识别成标题，整篇文档就只剩十几个硬边界，段落会被塞进巨大的
    同一节里。判定刻意保守：
    - 只认编号形态或加粗独占一行；
    - 太长的行不认（更像正文句子）；
    - 以句号、逗号、冒号结尾的不认（更像列表项 / 标签）；
    - 目录行不认。
    """
    text = line.strip()
    if not text or _is_toc_line(text):
        return None
    bold = _BOLD_ONLY_RE.match(text)
    candidate = bold.group(1).strip() if bold else text
    if not candidate or len(candidate) > 80:
        return None
    if candidate.endswith(("。", "；", "，", ",", "：", ":", "！", "？")):
        return None

    if _CN_CHAPTER_RE.match(candidate):
        return 2, candidate
    if _CN_SECTION_RE.match(candidate):
        return 3, candidate
    number = _NUM_HEADING_RE.match(candidate)
    if number:
        dots = number.group(1).count(".")
        return min(5, 3 + dots), candidate
    return None


def _section_path(stack: list[tuple[int, str]]) -> str:
    return " > ".join(title for _, title in stack)


def _strip_markdown(text: str) -> str:
    """标题 / 表标题取纯文字，`**` 之类的标记不进 section。"""
    return text.replace("**", "").strip()


@dataclass
class _Block:
    """Markdown 里的一个结构块：一个段落、一张表、一段代码或一个标题。"""

    text: str
    section: str
    kind: str = "text"
    heading_level: int = 0
    heading_title: str = ""
    # hard：章节标题，必须断开；soft：小节标题，只作为优先断点，不强制断开
    heading_strength: str = "soft"
    caption: str = ""
    noise: bool = False


def _looks_like_caption(text: str) -> bool:
    """表格前面那一行是不是表标题 / 表前短标题。

    除了「表3 …」「图表1-…」这种编号标题，还接受短、无句末标点的独立行
    （例如「专家论证意见」）。这类行不单独成块，而是挂到表格上随表格走。
    """
    first = text.strip().splitlines()[0] if text.strip() else ""
    if not first or len(first) > 120:
        return False
    if _CAPTION_RE.match(first):
        return True
    return (
        len(first) <= 40
        and "|" not in first
        and not first.endswith(("。", "；", "，", ",", "：", ":"))
    )


def _front_metadata_text(blocks: list[_Block]) -> str:
    """从封面 / 前置页提取一小段可检索的文档信息。

    封面整体不进索引，但标题、编制单位、日期、制修订人 / 审核人这些信息
    经常会被问到。这里只提取结构化的一小段，不把 Logo OCR、整张封面表塞进去。
    """
    title = ""
    dates: list[str] = []
    issuers: list[str] = []
    roles: list[str] = []
    notes: list[str] = []

    for block in blocks:
        if block.noise:
            continue
        text = block.text.strip()
        if not text or text.startswith("> **图中文字**"):
            continue
        if block.kind == "table":
            for line in text.splitlines():
                if not line.lstrip().startswith("|") or _is_table_separator(line):
                    continue
                cells = _table_cells(line)
                if len(cells) < 2:
                    continue
                key = re.sub(r"\s+", "", cells[0].strip("* ")).rstrip("：:")
                value = cells[1].strip("* ")
                if value and any(token in key for token in ("制", "审", "编写", "编制", "负责")):
                    roles.append(f"{key}：{value}")
            continue

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            date_match = _FRONT_DATE_RE.search(line)
            if date_match:
                dates.append(date_match.group(0))
                continue
            if "教务处" in line or line.endswith("制") or (
                "学院" in line and "编制" in line
            ):
                issuers.append(line)
                continue
            if "说明" in line and len(line) <= 60:
                notes.append(line)
                continue
            if not title and len(line) <= 80:
                title = line

    lines: list[str] = []
    if title:
        lines.append(f"文档标题：{title}")
    if issuers:
        lines.append(f"编制单位：{'；'.join(dict.fromkeys(issuers))}")
    if dates:
        lines.append(f"编制/发布日期：{'；'.join(dict.fromkeys(dates))}")
    lines.extend(dict.fromkeys(roles))
    if notes:
        lines.append(f"说明：{'；'.join(dict.fromkeys(notes))}")
    if not lines:
        return ""
    return ("文档信息\n" + "\n".join(lines))[:1000]


def split_blocks(markdown: str) -> list[_Block]:
    """把 Markdown 拆成结构块，并给每块标上所属标题路径。

    代码块内部不按空行断（那会把代码切碎）；连续的表格行归成一块；
    标题自己成一块，好让切分在标题处断开。目录行与表格标题单独标记：
    目录不进索引，表格标题挂到表格块上，切表时随每片一起走。
    """
    blocks: list[_Block] = []
    stack: list[tuple[int, str]] = []
    buffer: list[str] = []
    in_fence = False
    in_table = False

    def flush(kind_hint: str = "text") -> None:
        nonlocal in_table
        text = "\n".join(buffer).strip()
        buffer.clear()
        was_table = in_table
        in_table = False
        if not text:
            return
        kind = "table" if was_table else kind_hint
        block = _Block(text=text, section=_section_path(stack), kind=kind)
        if kind == "table" and stack:
            # 紧挨在表格前面的短行如果是「表3 …」，就是表标题：
            # 挂到表格块上，并让原块不再单独进索引，避免重复。
            # 首个硬标题之前是封面 / 前置页，那里的标题是文档标题，
            # 不能当成表标题，交给前置页整块打包。
            previous = blocks[-1] if blocks else None
            if (
                previous is not None
                and previous.kind == "text"
                and not previous.heading_level
                and _looks_like_caption(previous.text)
            ):
                block.caption = _strip_markdown(previous.text.splitlines()[0])
                previous.noise = True
        blocks.append(block)

    for raw_line in markdown.split("\n"):
        line = _clean_line(raw_line)

        if _FENCE_RE.match(line):
            in_fence = not in_fence
            buffer.append(line)
            if not in_fence:  # 围栏闭合，整段代码作为一块
                flush("code")
            continue
        if in_fence:
            buffer.append(line)
            continue

        heading = _HEADING_RE.match(line.strip())
        promoted = None if heading else _promote_heading(line)
        if heading or promoted:
            flush()
            if heading:
                level = len(heading.group("hashes"))
                title = heading.group("title").strip()
                strength = "hard"
            else:
                level, title = promoted  # type: ignore[misc]
                # 章级编号（一、二、…）当硬边界；小节（（一）/1.）当软边界，
                # 不改变 section，只作为打包时的优先断点
                strength = "hard" if level <= 2 else "soft"
            if strength == "hard":
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, _strip_markdown(title)))
            blocks.append(
                _Block(
                    text=line.strip(),
                    section=_section_path(stack),
                    kind="heading",
                    heading_level=level,
                    heading_title=_strip_markdown(title),
                    heading_strength=strength,
                )
            )
            continue

        # 行内加粗小标题：`**（二）专业论证阶段** 在充分调研…`
        # 把标题和同一行的正文拆成两块，标题按软标题处理，正文跟随其下
        inline = _INLINE_BOLD_HEADING_RE.match(line.strip())
        if inline:
            title = inline.group("title").strip()
            rest = inline.group("rest").strip()
            promoted_inline = _promote_heading(f"**{title}**")
            if promoted_inline and rest:
                flush()
                level = promoted_inline[0]
                strength = "hard" if level <= 2 else "soft"
                if strength == "hard":
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    stack.append((level, _strip_markdown(title)))
                section = _section_path(stack)
                blocks.append(
                    _Block(
                        text=f"**{title}**",
                        section=section,
                        kind="heading",
                        heading_level=level,
                        heading_title=_strip_markdown(title),
                        heading_strength=strength,
                    )
                )
                blocks.append(_Block(text=rest, section=section, kind="text"))
                continue

        if _is_toc_line(line):
            flush()
            blocks.append(
                _Block(
                    text=line.strip(),
                    section=_section_path(stack),
                    kind="noise",
                    noise=True,
                )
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
    """
    if index <= 0 or index > len(text):
        return False
    char = text[index - 1]
    if char in _SENTENCE_END:
        return True
    if char != ".":
        return False
    return index >= len(text) or text[index] in _SENTENCE_TAIL


def _cut_point(text: str, limit: int) -> int:
    """在 limit 附近找一个不劈开句子的切点，返回切到哪个下标（不含）。"""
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


def _split_code(text: str, limit: int) -> list[str]:
    """把超长代码块按行切开，每片自带围栏（含语言标记）。"""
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


# ── 表格：归一化、重复表头、行自描述 ─────────────────────────────────────────


def _compact_cell(cell: str) -> str:
    return re.sub(r"\s+", " ", cell).strip()


def _compact_table_line(line: str) -> str:
    """把 docling 的列对齐空格压掉，`| a   | b |` -> `| a | b |`。

    表头被空格撑到上千字是表格被切碎的根因：预算还没装数据就被表头吃完了。
    压空格不改变语义，却能让绝大多数表格重新回到「重复表头按行切」的路径。
    """
    stripped = line.strip()
    if not stripped.startswith("|"):
        return stripped
    cells = [_compact_cell(cell) for cell in stripped.strip("|").split("|")]
    return "| " + " | ".join(cells) + " |"


def _compact_table(text: str) -> str:
    return "\n".join(
        _compact_table_line(line)
        for line in text.splitlines()
        if line.strip()
    )


def _is_table_separator(line: str) -> bool:
    """`| --- | :--: |` 这种表格分隔行。"""
    body = line.strip().strip("|").strip()
    if not body:
        return False
    allowed = set("-: ")
    return all(cell.strip() and set(cell.strip()) <= allowed for cell in body.split("|"))


def _table_cells(line: str) -> list[str]:
    return [_compact_cell(cell) for cell in line.strip().strip("|").split("|")]


def _with_caption(text: str, caption: str) -> str:
    if not caption or text.lstrip().startswith("表："):
        return text
    return f"表：{caption}\n{text}"


# 表格子块的字节预算：与字符预算同时生效。Milvus 的字段上限按字节算，
# 纯中文按 3 字节/字，只盯字符数会让长表在入库前被静默截断。
def _byte_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _fits(text: str, max_chars: int, max_bytes: int) -> bool:
    return len(text) <= max_chars and _byte_len(text) <= max_bytes


def _split_by_bytes(text: str, max_chars: int, max_bytes: int) -> list[str]:
    """按字符预算切文本，同时保证每一片不超过字节预算。

    先按句子边界找字符切点；如果字节仍超限，再逐步缩短窗口直到装得下，
    宁可切得短一点，也不能让整块在入库时被截掉尾部。
    """
    parts: list[str] = []
    rest = text
    while rest:
        if _fits(rest, max_chars, max_bytes):
            parts.append(rest.strip())
            break
        limit = min(len(rest), max(1, max_chars))
        while limit > 1 and _byte_len(rest[:limit]) > max_bytes:
            # 中文 3 字节/字，一次缩 1/8 能较快逼近字节上限
            limit = max(1, limit - max(1, limit // 8))
        cut = _cut_point(rest, limit)
        if cut <= 0:
            cut = limit
        parts.append(rest[:cut].strip())
        rest = rest[cut:].lstrip()
    return [part for part in parts if part]


def _rows_as_kv(
    header: list[str],
    rows: list[str],
    limit: int,
    caption: str,
    max_bytes: int = 0,
) -> list[str]:
    """把表格行转成「列名：值」的自描述文本。

    表头比整块预算还宽、或单行数据超预算时使用。每一行自带列名，
    不再依赖「表头在上一块」，切到哪一块都能看懂。
    """
    prefix = f"表：{caption}" if caption else ""
    byte_limit = max_bytes if max_bytes > 0 else 10**9
    pieces: list[str] = []
    current: list[str] = []
    size = len(prefix) + 1 if prefix else 0
    size_bytes = _byte_len(prefix) + 1 if prefix else 0

    def flush() -> None:
        nonlocal size, size_bytes
        if not current:
            return
        body = "\n".join(current)
        pieces.append(f"{prefix}\n{body}" if prefix else body)
        current.clear()
        size = len(prefix) + 1 if prefix else 0
        size_bytes = _byte_len(prefix) + 1 if prefix else 0

    for row in rows:
        cells = _table_cells(row)
        pairs = [
            f"{header[index] if index < len(header) else f'列{index + 1}'}：{value}"
            for index, value in enumerate(cells)
            if value
        ]
        if not pairs:
            continue
        row_lines: list[str] = []
        for pair in pairs:
            if not _fits(pair, limit, byte_limit):
                # 单个值比整块预算还长：按字数与字节双预算切开，至少保住列名前缀
                label = pair.split("：", 1)[0] + "："
                for part in _split_by_bytes(
                    pair[len(label):], max(1, limit - len(label)), byte_limit
                ):
                    row_lines.append(f"{label}{part}")
            else:
                row_lines.append(pair)
        for row_line in row_lines:
            extra = len(row_line) + (1 if current else 0)
            extra_bytes = _byte_len(row_line) + (1 if current else 0)
            if current and (size + extra > limit or size_bytes + extra_bytes > byte_limit):
                flush()
            current.append(row_line)
            size += extra
            size_bytes += extra_bytes
    flush()
    return pieces


def _table_pieces(
    text: str, limit: int, caption: str = "", max_bytes: int = 0
) -> list[tuple[str, bool]]:
    """把一张表切成自解释的片段，返回 (片段, 是否自带表头)。

    优先「重复表头按行切」；表头过宽或单行超预算时退回行自描述。
    无论哪条路径，都不会从单元格中间切断。
    """
    compact = _compact_table(text)
    byte_limit = max_bytes if max_bytes > 0 else 10**9
    lines = [line for line in compact.splitlines() if line.strip()]
    if not lines:
        return []
    if len(lines) >= 2 and _is_table_separator(lines[1]):
        header_line, separator, rows = lines[0], lines[1], lines[2:]
    elif lines[0].startswith("|"):
        # 缺少分隔行但第一行像表头：仍按「第一行表头 + 行自描述」切，
        # 比把整张表当普通长文本硬切更容易读，也不会丢列名
        header_cells = _table_cells(lines[0])
        return [
            (piece, True)
            for piece in _rows_as_kv(
                header_cells, lines[1:], limit, caption, max_bytes=byte_limit
            )
        ]
    else:
        # 完全不像表格：按普通长文本切，并明确标记表头不完整
        return [(_with_caption(compact, caption), False)] if _fits(
            compact, limit, byte_limit
        ) else [
            (_with_caption(piece, caption), False)
            for piece in _split_by_bytes(compact, limit, byte_limit)
        ]
    header_cells = _table_cells(header_line)
    caption_line = f"表：{caption}\n" if caption else ""
    header_cost = len(caption_line) + len(header_line) + 1 + len(separator)
    header_bytes = _byte_len(caption_line) + _byte_len(header_line) + 1 + _byte_len(separator)

    if header_cost + 1 > limit or header_bytes + 1 > byte_limit:
        return [
            (piece, True)
            for piece in _rows_as_kv(
                header_cells, rows, limit, caption, max_bytes=byte_limit
            )
        ]

    budget = limit - header_cost - 1
    budget_bytes = byte_limit - header_bytes - 1
    if any(
        len(row) > budget or _byte_len(row) > budget_bytes for row in rows
    ):
        return [
            (piece, True)
            for piece in _rows_as_kv(
                header_cells, rows, limit, caption, max_bytes=byte_limit
            )
        ]

    pieces: list[str] = []
    current: list[str] = []
    size = 0
    size_bytes = 0
    for row in rows:
        row_bytes = _byte_len(row)
        if current and (
            size + len(row) + 1 > budget or size_bytes + row_bytes + 1 > budget_bytes
        ):
            pieces.append(_with_caption("\n".join([caption_line + header_line, separator, *current]), caption))
            current, size, size_bytes = [], 0, 0
        current.append(row)
        size += len(row) + 1
        size_bytes += row_bytes + 1
    if current:
        pieces.append(_with_caption("\n".join([caption_line + header_line, separator, *current]), caption))
    if not pieces:
        pieces.append(_with_caption("\n".join([caption_line + header_line, separator]), caption))
    return [(piece, True) for piece in pieces]


def _split_block_ex(
    block: _Block, options: ChunkOptions
) -> list[tuple[str, str, bool, str]]:
    """把一个结构块切成片段，返回 (文本, 类型, 是否自带表头, 父块正文)。"""
    limit = (
        options.table_max_chars
        if block.kind == "table"
        else options.max_chars
    )
    if block.kind == "table":
        # 父块 = 整张表（含表标题）；子块切得再细，命中后都能展开完整表。
        # 截到存储上限，避免超过 MySQL TEXT 的单列容量
        parent_text = _with_caption(_compact_table(block.text), block.caption)
        if len(parent_text) > _PARENT_MAX_CHARS:
            parent_text = parent_text[:_PARENT_MAX_CHARS] + "…"
        return [
            (text, "table", header_ok, parent_text)
            for text, header_ok in _table_pieces(
                block.text,
                limit,
                block.caption,
                max_bytes=settings.DOCUMENT_TABLE_CHUNK_MAX_BYTES,
            )
        ]
    if len(block.text) <= limit:
        return [(block.text, block.kind, True, "")]
    if block.kind == "code":
        return [(piece, "code", True, "") for piece in _split_code(block.text, limit)]
    return [(piece, block.kind, True, "") for piece in _split_long(block.text, limit)]


# ── 语义边界 ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Unit:
    """语义边界分析的最小单元：一段正文（可能由几个短段并成），或一个原子块。"""

    text: str
    start: int
    end: int
    section: str
    atomic: bool = False


def _semantic_units(blocks: list[_Block], min_unit_chars: int) -> list[_Unit]:
    """把结构块归成分析单元。

    连续正文段落攒够 min_unit_chars 才收一个单元——孤立的短段落会被并进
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
        if block.heading_strength == "hard" and block.heading_level:
            flush(index)
            section = block.section
            continue
        if block.kind in ("table", "code"):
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
    """校验注入进来的向量并做 L2 归一化。形状不对返回 None，由调用方回落结构切分。"""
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
        vectors.append([value / norm for value in vector] if norm > 0 else None)
    return vectors


def _cosine(left: list[float], right: list[float]) -> float:
    return sum(x * y for x, y in zip(left, right))


def _depth_scores(values: list[float], window: int) -> list[float]:
    """每个位置的「邻域落差」：两侧邻域里最高的相似度比它高多少（取平均）。"""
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
        scores.append(sum(max(0.0, peak - value) for peak in peaks) / len(peaks))
    return scores


def _hard_segments(blocks: list[_Block]) -> list[tuple[int, int]]:
    """标题与换节把文档切成互不相干的区间 [lo, hi)，软边界只在区间内部找。"""
    segments: list[tuple[int, int]] = []
    lo: Optional[int] = None
    section = ""
    for index, block in enumerate(blocks):
        if block.heading_strength == "hard" and block.heading_level:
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
    """按目标块长采纳软边界，返回要断开的位置（block 下标）。"""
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
    """算出软边界（block 下标）；算不出来返回 None，由调用方回落结构切分。"""
    limit = max(1, options.max_chars)
    target = max(1, int(limit * SENSITIVITY_FILL[options.sensitivity]))
    units = _semantic_units(blocks, settings.SEMANTIC_CHUNK_MIN_UNIT_CHARS)
    indexes = [index for index, unit in enumerate(units) if not unit.atomic]
    texts = [units[index].text for index in indexes]
    if len(texts) < 2:
        return set()
    max_units = int(settings.SEMANTIC_CHUNK_MAX_UNITS or 0)
    if max_units > 0 and len(texts) > max_units:
        # 超长文档的回退：几千个单元会产生几百次向量请求，收益远低于成本。
        # 直接按结构切分（标题/表格仍是硬边界），导入时间和费用都可控。
        log.info(
            "语义单元数 %d 超过上限 %d，已回落结构切分（SEMANTIC_CHUNK_MAX_UNITS）",
            len(texts),
            max_units,
        )
        return None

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
    return _adopt_boundaries(blocks, target, candidates)


# ── 打包 ─────────────────────────────────────────────────────────────────────


@dataclass
class _Draft:
    text: str
    section: str
    kind: str = "text"
    header_complete: bool = True
    parent_text: str = ""


def _pack_structured(blocks: list[_Block], options: ChunkOptions) -> list[_Draft]:
    """结构切分：硬标题断开，正文按预算打包，表格尽量与前文同组。"""
    drafts: list[_Draft] = []
    buffer: list[str] = []
    section = ""
    size = 0

    def flush(
        kind: str = "text",
        header_complete: bool = True,
        parent_text: str = "",
    ) -> None:
        nonlocal size
        text = "\n\n".join(buffer).strip()
        buffer.clear()
        size = 0
        if text:
            drafts.append(
                _Draft(
                    text=text,
                    section=section,
                    kind=kind,
                    header_complete=header_complete,
                    parent_text=parent_text,
                )
            )

    def append_table(
        text: str, header_ok: bool, table_section: str, parent_text: str
    ) -> None:
        """表格优先与当前块（标题 / 表前说明）合成一块；装不下再独立成块。"""
        buffered = "\n\n".join(buffer).strip()
        combined = (len(buffered) + 2 if buffered else 0) + len(text)
        if buffered and combined <= options.table_max_chars:
            buffer.append(text)
            flush("table", header_ok, parent_text)
            return
        flush()
        drafts.append(
            _Draft(
                text=text,
                section=table_section,
                kind="table",
                header_complete=header_ok,
                parent_text=parent_text,
            )
        )

    for block in blocks:
        if block.heading_strength == "hard" and block.heading_level:
            flush()
            section = block.section
            buffer.append(block.text)
            size = len(block.text)
            continue
        if block.section != section:
            flush()
            section = block.section

        for text, kind, header_ok, parent_text in _split_block_ex(block, options):
            if kind == "table":
                append_table(text, header_ok, block.section, parent_text)
                continue
            if buffer and size + len(text) + 2 > options.max_chars:
                flush()
                section = block.section
            if not buffer:
                section = block.section
            buffer.append(text)
            size += len(text) + (2 if len(buffer) > 1 else 0)

    flush()
    return drafts


def _pack_by_boundary(
    blocks: list[_Block], options: ChunkOptions, boundaries: set[int]
) -> list[_Draft]:
    """语义切分：在硬边界与采纳的软边界处断开；表格尽量与前文同组。"""
    drafts: list[_Draft] = []
    buffer: list[str] = []
    section = ""
    size = 0

    def flush(
        kind: str = "text",
        header_complete: bool = True,
        parent_text: str = "",
    ) -> None:
        nonlocal size
        text = "\n\n".join(buffer).strip()
        buffer.clear()
        size = 0
        if text:
            drafts.append(
                _Draft(
                    text=text,
                    section=section,
                    kind=kind,
                    header_complete=header_complete,
                    parent_text=parent_text,
                )
            )

    def append_table(
        text: str, header_ok: bool, table_section: str, parent_text: str
    ) -> None:
        buffered = "\n\n".join(buffer).strip()
        combined = (len(buffered) + 2 if buffered else 0) + len(text)
        if buffered and combined <= options.table_max_chars:
            buffer.append(text)
            flush("table", header_ok, parent_text)
            return
        flush()
        drafts.append(
            _Draft(
                text=text,
                section=table_section,
                kind="table",
                header_complete=header_ok,
                parent_text=parent_text,
            )
        )

    for index, block in enumerate(blocks):
        if block.heading_strength == "hard" and block.heading_level:
            flush()
            section = block.section
            buffer.append(block.text)
            size = len(block.text)
            continue
        if index in boundaries or block.section != section:
            flush()
            section = block.section

        for text, kind, header_ok, parent_text in _split_block_ex(block, options):
            if kind == "table":
                append_table(text, header_ok, block.section, parent_text)
                continue
            if buffer and size + len(text) + 2 > options.max_chars:
                flush()
                section = block.section
            if not buffer:
                section = block.section
            buffer.append(text)
            size += len(text) + (2 if len(buffer) > 1 else 0)

    flush()
    return drafts


def _has_body(text: str) -> bool:
    """这一块除了标题行以外还有别的内容吗。"""
    lines = [line for line in text.splitlines() if line.strip()]
    return any(not _HEADING_RE.match(line.strip()) for line in lines)


# ── 对外入口 ─────────────────────────────────────────────────────────────────


def _profile(blocks_all: list[_Block], blocks: list[_Block]) -> DocumentProfile:
    noise_chars = sum(len(b.text) for b in blocks_all if b.noise)
    table_chars = sum(len(b.text) for b in blocks if b.kind == "table")
    prose_chars = sum(len(b.text) for b in blocks if b.kind == "text")
    units = _semantic_units(blocks, settings.SEMANTIC_CHUNK_MIN_UNIT_CHARS)
    text_units = [unit for unit in units if not unit.atomic]

    max_table_row_chars = 0
    max_table_columns = 0
    for block in blocks:
        if block.kind != "table":
            continue
        lines = [line for line in block.text.splitlines() if line.strip()]
        if not lines:
            continue
        max_table_row_chars = max(max_table_row_chars, max(len(line) for line in lines))
        max_table_columns = max(max_table_columns, len(_table_cells(lines[0])))

    avg_text_unit_chars = (
        sum(len(unit.text) for unit in text_units) / len(text_units)
        if text_units
        else 0.0
    )
    return DocumentProfile(
        total_chars=sum(len(b.text) for b in blocks),
        prose_chars=prose_chars,
        table_chars=table_chars,
        noise_chars=noise_chars,
        block_count=len(blocks),
        heading_count=sum(1 for b in blocks if b.heading_level),
        table_count=sum(1 for b in blocks if b.kind == "table"),
        text_unit_count=len(text_units),
        max_table_row_chars=max_table_row_chars,
        max_table_columns=max_table_columns,
        avg_text_unit_chars=avg_text_unit_chars,
    )


# auto 策略下按文档画像调整参数时的几档取值。数值刻意保守：
# 正文块仍控制在几百字，表格块只给宽表更大的预算。
_AUTO_PROSE_SMALL_CHARS = 384
_AUTO_PROSE_LONG_CHARS = 640
_AUTO_TABLE_NARROW_CHARS = 800
_AUTO_TABLE_WIDE_CHARS = 1600
# 首个硬标题之前、且总字数不超过这个值的封面 / 前置页不进入索引。
# 超过这个值说明可能是真正的正文前言，不能直接丢
_FRONT_MATTER_MAX_CHARS = 2000


def _auto_tuned_options(
    options: ChunkOptions, profile: DocumentProfile, resolved_strategy: str
) -> tuple[ChunkOptions, Optional[str]]:
    """auto 策略下按文档画像决定块大小与灵敏度；用户显式传值时不覆盖。

    这不是模型 token 精确预算，而是「文档画像 + 保守档位」的确定性规则：
    短正文切小一点提高定位精度，长而连续的正文保留更大上下文；宽表给更大
    预算，避免表头 + 一行就超限；正文单元长时降低灵敏度、短时提高灵敏度。
    """
    if options.strategy != STRATEGY_AUTO:
        return options, None
    if (
        options.max_chars_explicit
        and options.table_max_chars_explicit
        and options.sensitivity_explicit
    ):
        return options, None

    max_chars = options.max_chars
    table_max = options.table_max_chars
    sensitivity = options.sensitivity
    reasons: list[str] = []

    if not options.max_chars_explicit:
        if 0 < profile.prose_chars <= 3000:
            max_chars = min(max_chars, _AUTO_PROSE_SMALL_CHARS)
            reasons.append(f"正文较短，正文块按 {max_chars} 字")
        elif profile.avg_text_unit_chars >= 500 and profile.prose_chars > 10000:
            max_chars = max(max_chars, _AUTO_PROSE_LONG_CHARS)
            reasons.append(f"正文段落较长，正文块放宽到 {max_chars} 字")

    if not options.table_max_chars_explicit:
        if profile.max_table_columns >= 20 or profile.max_table_row_chars >= 800:
            table_max = max(table_max, _AUTO_TABLE_WIDE_CHARS)
            reasons.append(f"存在宽表，表格块预算为 {table_max} 字")
        table_max = max(table_max, max_chars)

    # 结构切分不跑语义比较，灵敏度调了也没有意义；只在真正用语义时调整
    if not options.sensitivity_explicit and resolved_strategy == STRATEGY_SEMANTIC:
        if profile.avg_text_unit_chars >= 400:
            sensitivity = SENSITIVITY_LOW
            reasons.append("正文单元较长，语义灵敏度用低档")
        elif profile.text_unit_count >= 10 and profile.avg_text_unit_chars <= 100:
            sensitivity = SENSITIVITY_HIGH
            reasons.append("正文单元较短，语义灵敏度用高档")

    if not reasons:
        return options, None
    return (
        replace(
            options,
            max_chars=max_chars,
            table_max_chars=max(table_max, max_chars),
            sensitivity=sensitivity,
        ),
        "；".join(reasons),
    )


def _resolve_strategy(
    options: ChunkOptions, profile: DocumentProfile, embedder: Optional[Embedder]
) -> tuple[str, Optional[str]]:
    """把 auto 解析成实际策略，并返回回落原因（没有回落时为 None）。"""
    if options.strategy == STRATEGY_SEMANTIC:
        if embedder is None:
            return STRATEGY_STRUCTURE, "未配置可用的向量模型，语义切分未启用"
        return STRATEGY_SEMANTIC, None
    if options.strategy == STRATEGY_STRUCTURE:
        return STRATEGY_STRUCTURE, None
    # auto
    if embedder is None:
        return STRATEGY_STRUCTURE, "未配置可用的向量模型，已按结构切分"
    if profile.prose_chars < settings.AUTO_STRATEGY_MIN_PROSE_CHARS:
        return STRATEGY_STRUCTURE, (
            f"正文仅 {profile.prose_chars} 字，语义切分收益低，已按结构切分"
        )
    if profile.table_ratio >= settings.AUTO_STRATEGY_TABLE_RATIO and (
        profile.prose_chars < profile.table_chars
    ):
        return STRATEGY_STRUCTURE, "表格占比高，已优先按结构与表格切分"
    return STRATEGY_SEMANTIC, None


def _quality_of(
    chunks: list[TextChunk],
    *,
    requested: str,
    resolved: str,
    semantic_used: bool,
    fallback: Optional[str],
    profile: DocumentProfile,
    options: ChunkOptions,
    auto_tuned: bool = False,
    auto_reason: Optional[str] = None,
) -> ChunkQuality:
    table_chunks = [chunk for chunk in chunks if chunk.kind == "table"]
    header_ok = sum(1 for chunk in table_chunks if chunk.header_complete)
    oversize = sum(
        1
        for chunk in chunks
        if len(chunk.text)
        > (options.table_max_chars if chunk.kind == "table" else options.max_chars)
    )
    empty = sum(1 for chunk in chunks if not chunk.text.strip())
    warnings: list[str] = []
    # fallback 原因单独放在 semantic_fallback_reason 字段里，避免和 warnings 重复
    if table_chunks and header_ok < len(table_chunks):
        warnings.append(
            f"{len(table_chunks) - header_ok} 个表格块没有完整表头，建议检查表格结构"
        )
    if oversize:
        warnings.append(f"{oversize} 个块超过长度上限")
    if profile.noise_chars and profile.total_chars:
        ratio = profile.noise_chars / (profile.total_chars + profile.noise_chars)
        if ratio >= 0.05:
            warnings.append(f"目录/页眉等噪声约占 {ratio:.0%}，已从索引中排除")
    return ChunkQuality(
        requested_strategy=requested,
        resolved_strategy=resolved,
        semantic_used=semantic_used,
        semantic_fallback_reason=fallback,
        auto_tuned=auto_tuned,
        auto_reason=auto_reason,
        effective_max_chars=options.max_chars,
        effective_table_max_chars=options.table_max_chars,
        effective_sensitivity=options.sensitivity,
        chunk_count=len(chunks),
        total_chars=sum(len(chunk.text) for chunk in chunks),
        table_chunks=len(table_chunks),
        table_chunks_with_header=header_ok,
        oversize_chunks=oversize,
        empty_chunks=empty,
        profile=profile,
        warnings=warnings,
    )


# 父块正文的存储上限：MySQL TEXT 单列约 64KB，中文按 3 字节估算，
# 20000 字约 60KB，留一点余量；RAG 实际只取其中前 2000 字
_PARENT_MAX_CHARS = 20000


def _attach_parent_text(chunks: list[TextChunk]) -> list[TextChunk]:
    """给正文子块补父块：同一 section 的子块拼成父块正文。

    表格子块的父块在切表时已经确定为整张表，这里不覆盖。
    """
    section_parts: dict[str, list[str]] = {}
    for chunk in chunks:
        section_parts.setdefault(chunk.section, []).append(chunk.text)

    attached: list[TextChunk] = []
    for chunk in chunks:
        if chunk.parent_text:
            attached.append(chunk)
            continue
        parent = "\n\n".join(section_parts.get(chunk.section, []))
        if len(parent) > _PARENT_MAX_CHARS:
            parent = parent[:_PARENT_MAX_CHARS] + "…"
        attached.append(replace(chunk, parent_text=parent))
    return attached


def _prepend_metadata_chunk(
    chunks: list[TextChunk], metadata_text: str
) -> list[TextChunk]:
    """把封面提取出的文档信息作为单独一块放在最前面。"""
    if not metadata_text:
        return chunks
    meta = TextChunk(
        index=0,
        text=metadata_text,
        section="文档信息",
        kind="text",
        header_complete=True,
        token_count=len(metadata_text),
    )
    return [meta, *(replace(chunk, index=chunk.index + 1) for chunk in chunks)]


def _finalize(drafts: list[_Draft]) -> list[TextChunk]:
    """丢弃空块 / 只有标题的块，合并过短的正文块，生成最终块记录。"""
    min_chars = max(0, settings.DOCUMENT_CHUNK_MIN_CHARS)
    chunks: list[TextChunk] = []
    pending: Optional[_Draft] = None

    def emit(draft: _Draft) -> None:
        chunks.append(
            TextChunk(
                index=len(chunks),
                text=draft.text,
                section=draft.section,
                kind=draft.kind,
                header_complete=draft.header_complete,
                token_count=len(draft.text),
                parent_text=draft.parent_text,
            )
        )

    for draft in drafts:
        body = draft.text.strip()
        if not body or not _has_body(body):
            continue
        draft = _Draft(
            text=body,
            section=draft.section,
            kind=draft.kind,
            header_complete=draft.header_complete,
            parent_text=draft.parent_text,
        )
        if pending is not None:
            if draft.kind == "text" and draft.section == pending.section:
                body = f"{pending.text}\n\n{body}"
                draft = _Draft(
                    text=body,
                    section=pending.section,
                    kind="text",
                    parent_text="",
                )
                pending = None
            else:
                # 跨节不合并：短块跟着自己那一节的标题走，别把 section 串错
                emit(pending)
                pending = None
        if draft.kind == "text" and len(body) < min_chars:
            pending = draft
            continue
        emit(draft)

    if pending is not None:
        if chunks and chunks[-1].kind == "text" and chunks[-1].section == pending.section:
            last = chunks[-1]
            chunks[-1] = TextChunk(
                index=last.index,
                text=f"{last.text}\n\n{pending.text}",
                section=last.section,
                kind="text",
                header_complete=True,
                token_count=len(last.text) + 2 + len(pending.text),
            )
        else:
            emit(pending)
    return chunks


def plan_chunks(
    markdown: str,
    options: ChunkOptions,
    *,
    embedder: Optional[Embedder] = None,
) -> ChunkPlan:
    """切分正文并给出策略、文档画像与质量报告。"""
    blocks_all = split_blocks(markdown) if markdown and markdown.strip() else []
    blocks = [block for block in blocks_all if not block.noise]

    # 封面 / 前置页不进入索引：首个硬标题之前、且整体很短的内容视为封面。
    # 标记为 noise，只影响索引，不删展示用的 Markdown。
    first_hard = next(
        (
            index
            for index, block in enumerate(blocks)
            if block.heading_strength == "hard" and block.heading_level
        ),
        None,
    )
    metadata_text = ""
    if first_hard:
        front_chars = sum(len(block.text) for block in blocks[:first_hard])
        if front_chars <= _FRONT_MATTER_MAX_CHARS:
            metadata_text = _front_metadata_text(blocks[:first_hard])
            for block in blocks[:first_hard]:
                block.noise = True
            blocks = blocks[first_hard:]

    profile = _profile(blocks_all, blocks)
    requested = options.strategy
    # 先决定策略，再按文档画像调预算 / 灵敏度；显式传值的项保持不动。
    # 结构切分不需要调语义灵敏度，所以调整放在策略解析之后。
    resolved, fallback = _resolve_strategy(options, profile, embedder)
    effective_options, auto_reason = _auto_tuned_options(options, profile, resolved)

    semantic_used = False
    if resolved == STRATEGY_SEMANTIC:
        boundaries = _semantic_boundaries(
            blocks, effective_options, embedder  # type: ignore[arg-type]
        )
        if boundaries is None:
            resolved = STRATEGY_STRUCTURE
            fallback = fallback or "语义边界计算失败，已按结构切分"
            drafts = _pack_structured(blocks, effective_options)
        else:
            semantic_used = True
            drafts = _pack_by_boundary(blocks, effective_options, boundaries)
    else:
        drafts = _pack_structured(blocks, effective_options)

    chunks = _prepend_metadata_chunk(
        _attach_parent_text(_finalize(drafts)), metadata_text
    )
    quality = _quality_of(
        chunks,
        requested=requested,
        resolved=resolved,
        semantic_used=semantic_used,
        fallback=fallback,
        profile=profile,
        options=effective_options,
        auto_tuned=auto_reason is not None,
        auto_reason=auto_reason,
    )
    log.info(
        "文档分块完成：请求=%s 实际=%s 块=%d 表格块=%d 表头完整=%d 语义=%s%s",
        requested,
        resolved,
        len(chunks),
        quality.table_chunks,
        quality.table_chunks_with_header,
        semantic_used,
        f"（回落：{fallback}）" if fallback else "",
    )
    return ChunkPlan(
        chunks=chunks,
        strategy=resolved,
        requested_strategy=requested,
        profile=profile,
        quality=quality,
    )


def split_text(text: str, limit: int) -> list[str]:
    """按句子边界把一段纯文本切成不超过 limit 的片段（问答对等场景复用）。"""
    return _split_long(text, max(1, limit))


def chunk_markdown(
    markdown: str,
    options: ChunkOptions,
    *,
    embedder: Optional[Embedder] = None,
) -> list[TextChunk]:
    """按指定策略把 Markdown 正文切成块（兼容旧调用，返回块列表）。"""
    return plan_chunks(markdown, options, embedder=embedder).chunks
