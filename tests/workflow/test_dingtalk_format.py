"""钉钉消息格式适配。"""
from app.channels.dingtalk_format import adapt_markdown, adapt_text


def test_markdown_table_becomes_readable_list():
    source = """
查询结果如下：

| 项目 | 负责人 | 状态 |
| --- | --- | --- |
| 打印机 | 张三 | 处理中 |
| 网络 | 李四 | 已完成 |

请查收。
""".strip()
    result = adapt_markdown(source)
    assert "| ---" not in result
    assert "- **项目**：打印机；**负责人**：张三；**状态**：处理中" in result
    assert "- **项目**：网络；**负责人**：李四；**状态**：已完成" in result
    assert "请查收。" in result


def test_wide_table_becomes_code_block():
    source = """
| A | B | C | D | E |
| --- | --- | --- | --- | --- |
| 1 | 2 | 3 | 4 | 5 |
""".strip()
    result = adapt_markdown(source)
    assert result.startswith("```")
    assert "A" in result and "E" in result and "5" in result


def test_markdown_links_and_html_links():
    result = adapt_markdown('详情：<a href="https://example.com/a">点这里</a><br>结束')
    assert "[点这里](https://example.com/a)" in result
    assert "结束" in result and "<a" not in result


def test_text_links_are_expanded():
    result = adapt_text("详情：[点这里](https://example.com/a)\n结束")
    assert "点这里（https://example.com/a）" in result


def test_fenced_code_is_not_treated_as_table():
    source = "```text\n| a | b |\n| --- | --- |\n| 1 | 2 |\n```"
    assert adapt_markdown(source) == source


def test_plain_text_table_is_not_fenced():
    source = "| A | B | C | D | E |\n| --- | --- | --- | --- | --- |\n| 1 | 2 | 3 | 4 | 5 |"
    result = adapt_text(source)
    assert "```" not in result
    assert "A" in result and "5" in result
