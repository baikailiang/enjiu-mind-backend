"""钉钉消息格式适配。

钉钉机器人的 Markdown 对表格支持有限，直接把 GitHub 表格发过去会显示成
一堆竖线。这里把表格转成「字段：值」列表或等宽代码块，并把 HTML 链接/
换行转换掉；纯文本回复则把链接展开成「文字（URL）」。
"""
from __future__ import annotations

import re

_HTML_LINK_RE = re.compile(
    r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_BOLD_RE = re.compile(r"</?(?:b|strong)>", re.IGNORECASE)
_ITALIC_RE = re.compile(r"</?(?:i|em)>", re.IGNORECASE)
_CODE_RE = re.compile(r"</?code>", re.IGNORECASE)
_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_SEPARATOR_CELL_RE = re.compile(r"^:?-{3,}:?$")


def _split_row(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", text)]


def _is_separator(line: str) -> bool:
    if "|" not in line:
        return False
    cells = _split_row(line)
    return bool(cells) and all(_SEPARATOR_CELL_RE.match(cell) for cell in cells)


def _table_block(lines: list[str], start: int) -> tuple[list[str], list[list[str]], list[str]] | None:
    if start + 1 >= len(lines):
        return None
    header_line = lines[start]
    if "|" not in header_line or not _is_separator(lines[start + 1]):
        return None
    header = _split_row(header_line)
    separator = _split_row(lines[start + 1])
    if len(header) < 1 or len(separator) != len(header):
        return None
    rows: list[list[str]] = []
    index = start + 2
    while index < len(lines):
        line = lines[index]
        if not line.strip() or "|" not in line:
            break
        cells = _split_row(line)
        if len(cells) != len(header):
            break
        rows.append(cells)
        index += 1
    return header, rows, separator


def _table_to_markdown(header: list[str], rows: list[list[str]], *, fenced: bool = True) -> str:
    if len(header) <= 4:
        lines: list[str] = []
        for row in rows:
            parts = [
                f"**{name}**：{value}"
                for name, value in zip(header, row)
                if value not in ("", "—", "-")
            ]
            lines.append("- " + ("；".join(parts) if parts else "—"))
        if not lines:
            lines.append("- " + "；".join(f"**{name}**" for name in header))
        return "\n".join(lines)

    widths = [len(name) for name in header]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))
    widths = [min(width, 24) for width in widths]

    def render(cells: list[str]) -> str:
        return " | ".join(
            value[: width].ljust(width) for value, width in zip(cells, widths)
        ).rstrip()

    body = [render(header), "-+-".join("-" * width for width in widths)]
    body.extend(render(row) for row in rows)
    return "```\n" + "\n".join(body) + "\n```"


def _tables_to_text(text: str, *, markdown: bool) -> str:
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    output: list[str] = []
    index = 0
    in_fence = False
    while index < len(lines):
        line = lines[index]
        if line.strip().startswith("```"):
            in_fence = not in_fence
            output.append(line)
            index += 1
            continue
        if not in_fence:
            block = _table_block(lines, index)
            if block is not None:
                header, rows, _ = block
                output.append(_table_to_markdown(header, rows, fenced=markdown))
                index += 2 + len(rows)
                continue
        output.append(line)
        index += 1
    return "\n".join(output)


def _inline_to_markdown(text: str) -> str:
    value = _HTML_LINK_RE.sub(lambda m: f"[{m.group(2).strip()}]({m.group(1).strip()})", text)
    value = _BR_RE.sub("\n", value)
    value = _BOLD_RE.sub("**", value)
    value = _ITALIC_RE.sub("*", value)
    value = _CODE_RE.sub("`", value)
    value = _TAG_RE.sub("", value)
    return value


def _inline_to_text(text: str) -> str:
    value = _HTML_LINK_RE.sub(
        lambda m: f"{m.group(2).strip()}（{m.group(1).strip()}）", text
    )
    value = _MD_LINK_RE.sub(lambda m: f"{m.group(1)}（{m.group(2)}）", value)
    value = _BR_RE.sub("\n", value)
    value = _TAG_RE.sub("", value)
    return value


def adapt_markdown(text: str) -> str:
    value = _inline_to_markdown(_tables_to_text(text, markdown=True))
    return re.sub(r"\n{3,}", "\n\n", value).strip()


def adapt_text(text: str) -> str:
    value = _inline_to_text(_tables_to_text(text, markdown=False))
    value = value.replace("**", "").replace("`", "")
    return re.sub(r"\n{3,}", "\n\n", value).strip()
