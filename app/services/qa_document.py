"""问答对文档的解析与分块。

向导「数据录入」里选「问答对文档」时走这条路：文件不做版面解析，直接读成一组组
「问题 / 答案」，**一组问答就是一块**——它本来就是一个完整的检索单元，切成两半
（问题在一块、答案在另一块）比不切还糟，所以这里不参与语义 / 定长切分。

支持的类型（与前端向导的接受列表一致）：
- `.txt` 纯文本：`问题：` 起头写问题、`答案：` 另起一段写答案，**两边都可以多行**（见 `_parse_txt`）
- `.xlsx` Excel：一列问题、一列答案，多 sheet 全部读
- `.csv` Excel 另存为的通用交换格式，读法同 Excel

解析不出来时**报错而不是静默当普通文档**：用户明确选了「问答对文档」，按普通文档
解析会得到一堆乱七八糟的块，且没有任何提示。
"""
import csv
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from app.services import text_chunker

log = logging.getLogger(__name__)

# 问答对文档允许的扩展名。`.xls`（老版二进制）读不了，前端白名单也把它归为
# 「请另存为 .xlsx」，两边口径一致
QA_EXTENSIONS = frozenset({".txt", ".xlsx", ".csv"})

# 单条问答的字数上限。超过就按句子切开、每片重复问题。
# 定这个数的两个理由：向量库的文本字段上限是 8192 字节（中文 3 字节/字，约 2730 字），
# 超了会被截断（尾部内容检索不到）；bge-m3 的输入上限 8192 token 也在同一量级
QA_MAX_PAIR_CHARS = 2000

# 结果详情里显示的「分块策略」标签。**这不是分块策略**（分块策略只有语义 / 定长两种），
# 只是让任务详情里能看出这批数据是按问答对进的库
RESULT_STRATEGY_LABEL = "qa"

# txt 里「问题<分隔符>答案」的分隔符。制表符是一行式最常见的写法（Excel 复制粘贴
# 过来就是一列一个 Tab），竖线是文档里好手写的写法
_LINE_SEPARATORS = ("\t", "|", "｜")

# 起头标记：问题行 / 答案行。中英文都认，冒号全角半角都认，标记后不跟内容也行
# （内容可以写到下一行去）。备选是按顺序回溯的，所以 `问` 写在 `问题` 前面也能匹配到
# 「问题：」——先试 `问` 时 `题` 落不进冒号字符集，会回溯到 `问题`。
_QUESTION_RE = re.compile(r"^\s*(?:Q|q|问|问题)\s*\d*\s*[:：.、]\s*(?P<text>.*)$")
_ANSWER_RE = re.compile(r"^\s*(?:A|a|答|答案)\s*\d*\s*[:：.、]\s*(?P<text>.*)$")

# Excel 表头里出现这些词就认为是表头行（不是数据）
_HEADER_WORDS = {
    "问题", "答案", "提问", "回答", "question", "answer", "q", "a", "问", "答",
}


@dataclass(frozen=True)
class QaPair:
    """一组问答。`section` 放来源标签（Excel 的表名），检索结果里能看出数据来自哪张表。"""

    question: str
    answer: str
    section: str = ""
    # 在源文件里的位置描述（txt 的行号区间 / Excel 的行号），出问题时能指回原文
    location: str = ""


def is_qa_document(filename: str) -> bool:
    """扩展名够不够格当问答对文档。"""
    return Path(filename).suffix.lower() in QA_EXTENSIONS


def qa_extensions_hint() -> str:
    """给用户看的可接受扩展名，报错文案与前端保持一致。"""
    return " / ".join(sorted(ext.lstrip(".") for ext in QA_EXTENSIONS))


def parse_qa_pairs(source_path: Path) -> list[QaPair]:
    """按扩展名分发到具体解析器，返回问答对列表（保持文件里的先后顺序）。"""
    suffix = source_path.suffix.lower()
    if suffix == ".txt":
        pairs = _parse_txt(source_path)
    elif suffix in (".xlsx", ".csv"):
        pairs = _parse_table(source_path)
    else:
        raise ValueError(
            f"问答对文档不支持 {suffix or '无扩展名'} 格式，"
            f"请上传 {qa_extensions_hint()} 之一"
        )

    if not pairs:
        raise ValueError(
            "没有从这份文件里识别出问答对。请按模板整理："
            "txt 先写「问题：」，再另起一段写「答案：」，问题和答案都可以写多行；"
            "Excel 第一列问题、第二列答案（可以有表头行）"
        )
    log.info("问答对文档解析完成：文件=%s 组=%d", source_path.name, len(pairs))
    return pairs


# ── txt ───────────────────────────────────────────────────────────────


def _parse_txt(source_path: Path) -> list[QaPair]:
    """解析纯文本问答对。主写法是「问题：」起头、「答案：」另起一段。

    **问题和答案都可以写多行**——所以不能靠标记逐行配对，得记着「现在在收问题还是收答案」：

        问题：整机保修期是多久？保修范围包含哪些部件？   ← 问题（可多行）
        答案：整机 12 个月，主要部件 24 个月，            ← 答案（可多行）
        主要部件包括电机、控制器。

        问题：可以上门维修吗？                          ← 新的一组
        答案：城区 24 小时内上门。

    一组到下一组的分界只有一个：**再次出现问题标记**。组与组之间留不留空行都行——
    空行一律忽略，所以「有没有空行」不影响解析结果。

    另外容错两种写法，与上面共用同一个状态机，只是认的标记更多：
    - `问题<Tab或|>答案`（Excel 两列复制粘贴过来就是 Tab），只在还没进入任何一组时才试；
    - 英文 `Q:` / `A:` 与中文 `问：` / `答：`，都当标记用。
    """
    # 纯文本的编码兜底只有一处实现，复用解析器里那份（BOM 优先于编码猜测那套逻辑）
    from app.services.document_parser import _read_plain_text

    lines = _read_plain_text(source_path).splitlines()
    pairs: list[QaPair] = []

    question: list[str] = []
    answer: list[str] = []
    # 已经写过「答案：」→ 后面的续行归答案；否则归问题。这就是「两边都能多行」的关键
    in_answer = False
    start_line = 0

    def flush(end_line: int) -> None:
        nonlocal question, answer, in_answer
        head = "\n".join(question).strip()
        body = "\n".join(answer).strip()
        if head and body:
            pairs.append(
                QaPair(
                    question=head,
                    answer=body,
                    location=f"第 {start_line + 1}-{end_line} 行",
                )
            )
        elif head:
            # 有问题没答案：跳过并记一笔，方便用户回头查这份文件
            log.warning("问答对文档里有问题没有答案，已跳过：第 %d 行", start_line + 1)
        question, answer, in_answer = [], [], False

    for index, raw in enumerate(lines):
        line = raw.rstrip()
        if not line.strip():
            continue

        question_hit = _QUESTION_RE.match(line)
        if question_hit:
            # 新的问题标记一定意味着上一组结束（答案可以多行，只能靠这里收尾）
            if question or answer:
                flush(index)
            question = [question_hit.group("text").strip()]
            start_line = index
            continue

        # 答案标记要已经进了一组才认：文档开头孤零零一个「答：…」不该凭空产出一组
        answer_hit = _ANSWER_RE.match(line)
        if answer_hit and (question or answer):
            in_answer = True
            text = answer_hit.group("text").strip()
            if text:
                answer.append(text)
            continue

        if question:
            # 有标记起头之后的普通行都是续行：还没见「答案：」→ 续问题，见过 → 续答案
            (answer if in_answer else question).append(line.strip())
            continue

        # 还没进入任何一组：试试「问题<分隔符>答案」这种一行一组的写法
        pair = _split_line_pair(line)
        if pair is not None:
            pairs.append(QaPair(question=pair[0], answer=pair[1], location=f"第 {index + 1} 行"))
            continue

        # 既不是标记、也没有分隔符：当不上问答对的普通行丢掉（标题、注释之类），
        # 但只丢这一行，不影响其它行
        log.debug("问答对文档里跳过一行未识别的文本：第 %d 行", index + 1)

    flush(len(lines))
    return pairs


def _split_line_pair(line: str) -> tuple[str, str] | None:
    """把「问题<分隔符>答案」拆开；没有分隔符就返回 None。"""
    for separator in _LINE_SEPARATORS:
        if separator in line:
            head, _, tail = line.partition(separator)
            question, answer = head.strip(), tail.strip()
            # 表头行（问题|答案）不当数据
            if question.lower() in _HEADER_WORDS and answer.lower() in _HEADER_WORDS:
                return None
            if question and answer:
                return question, answer
            return None
    return None


# ── Excel / CSV ───────────────────────────────────────────────────────


def _parse_table(source_path: Path) -> list[QaPair]:
    """解析 Excel / CSV：第一列问题、第二列答案，多 sheet 全部读。"""
    if source_path.suffix.lower() == ".csv":
        return _parse_csv(source_path)
    return _parse_xlsx(source_path)


def _parse_csv(source_path: Path) -> list[QaPair]:
    from app.services.document_parser import _read_plain_text

    content = _read_plain_text(source_path)
    rows = list(csv.reader(content.splitlines()))
    return _pairs_from_rows(rows, section="")


def _parse_xlsx(source_path: Path) -> list[QaPair]:
    from openpyxl import load_workbook

    # read_only：大表不必整个读进内存；data_only：取公式的计算结果而不是公式本身
    workbook = load_workbook(source_path, read_only=True, data_only=True)
    try:
        multiple = len(workbook.sheetnames) > 1
        pairs: list[QaPair] = []
        for name in workbook.sheetnames:
            sheet = workbook[name]
            rows = [list(row) for row in sheet.iter_rows(values_only=True)]
            # 表名只在多表时有意义：单表文档的 section 留空，免得每个块都挂一个多余标签
            section = name if multiple else ""
            pairs.extend(_pairs_from_rows(rows, section=section))
        return pairs
    finally:
        workbook.close()


def _pairs_from_rows(rows: list[list[object]], *, section: str) -> list[QaPair]:
    """把「第一列问题、第二列答案」的二维表读成问答对。"""
    pairs: list[QaPair] = []
    for index, row in enumerate(rows):
        if not row:
            continue
        question = _clean_cell(row[0] if len(row) > 0 else "")
        answer = _clean_cell(row[1] if len(row) > 1 else "")
        if not question and not answer:
            continue
        if index == 0 and _looks_like_header(question, answer):
            continue
        if not question or not answer:
            # 只有一半的行跳过并记账：常见于表格里的分隔行、备注行
            log.info("问答对文档跳过只有一半内容的行：第 %d 行", index + 1)
            continue
        pairs.append(
            QaPair(
                question=question,
                answer=answer,
                section=section,
                location=f"第 {index + 1} 行",
            )
        )
    return pairs


def _looks_like_header(question: str, answer: str) -> bool:
    return (
        question.strip().lower() in _HEADER_WORDS
        and answer.strip().lower() in _HEADER_WORDS
    )


def _clean_cell(value: object) -> str:
    """单元格值转字符串：数字/日期按原样写出来，None 变空串。"""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        # Excel 里存成数字的 12.0 读出来是浮点，写成「12」更像人写的东西
        return str(int(value))
    return str(value).strip()


# ── 切块与展示 ────────────────────────────────────────────────────────


def pair_text(pair: QaPair) -> str:
    """一组问答写进向量库时的正文。问题在前：用户提问往往就是原问题的说法，
    把问题原文留在块里，这一块才容易被问中。"""
    return f"Q: {pair.question}\nA: {pair.answer}"


def chunk_pairs(pairs: list[QaPair]) -> list[text_chunker.TextChunk]:
    """一组问答一块。超长的一组按句子切开，**每一片都重复问题**。

    重复问题的道理和表格重复表头一样：一片只写着答案的正文，单独看不知道在回答什么。
    """
    chunks: list[text_chunker.TextChunk] = []
    for pair in pairs:
        text = pair_text(pair)
        if len(text) <= QA_MAX_PAIR_CHARS:
            chunks.append(
                text_chunker.TextChunk(
                    index=len(chunks),
                    text=text,
                    section=pair.section,
                    token_count=len(text),
                )
            )
            continue

        head = f"Q: {pair.question}\n"
        # 超长的一组按句子切开；每片重复问题，单独看也知道在回答什么
        pieces = text_chunker.split_text(
            pair.answer, max(1, QA_MAX_PAIR_CHARS - len(head))
        )
        if not pieces:
            continue
        log.info(
            "问答对超过 %d 字，按句子切成 %d 片：%s",
            QA_MAX_PAIR_CHARS,
            len(pieces),
            pair.question[:24],
        )
        for piece in pieces:
            content = f"{head}{piece}"
            chunks.append(
                text_chunker.TextChunk(
                    index=len(chunks),
                    text=content,
                    section=pair.section,
                    token_count=len(content),
                )
            )
    return chunks


def to_markdown(pairs: list[QaPair], filename: str) -> str:
    """把问答对渲染成 Markdown。

    这份 Markdown 只用于任务详情里给人看（也可以直接打开 content.md 核对解析结果），
    真正进向量库的是 `chunk_pairs` 的结果——两者分开，是为了让「一组问答一块」这件事
    不受 Markdown 结构影响。
    """
    stem = Path(filename).stem
    lines = [f"# 问答对：{stem}", ""]
    for index, pair in enumerate(pairs, start=1):
        lines.append(f"## {index}. {pair.question}")
        lines.append("")
        lines.append(pair.answer)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def options_from_config(config: dict) -> bool:
    """向导选的「问答对文档」标记是否生效。

    取值认 `contentFormat == "qa"`，也认平铺写法；认不出就走常规文档解析。
    """
    raw = config.get("contentFormat")
    if raw is None:
        return False
    return str(raw).strip().lower() == "qa"
