"""配图文字注入：表格内的图片不能破坏 Markdown 表格结构。"""
from app.services import document_parser


def test_table_cell_picture_text_moves_after_table():
    markdown = (
        "| 姓名 | 签名 |\n"
        "| --- | --- |\n"
        "| 张三 | <!-- image --> |\n"
        "| 李四 | <!-- image --> |\n"
        "\n"
        "专家意见正文\n"
    )
    picture_texts = {
        "picture_1.png": "> **图中文字**：张 三",
        "picture_2.png": "> **图中文字**：李 四",
    }

    result = document_parser._inject_picture_texts(
        markdown, ["picture_1.png", "picture_2.png"], picture_texts
    )
    lines = result.split("\n")

    # 表格四行完整连续：图片链接留在单元格里，没有空行 / 引用块插进去
    assert lines[:4] == [
        "| 姓名 | 签名 |",
        "| --- | --- |",
        "| 张三 | ![picture_1](picture_1.png) |",
        "| 李四 | ![picture_2](picture_2.png) |",
    ]

    # 配图文字没有丢：移到表后，并用渲染时不可见的引用定义标明归属，仍参与分块 / 检索
    assert "[//]: # (picture: picture_1.png)" in result
    assert "[//]: # (picture: picture_2.png)" in result
    assert "> **图中文字**：张 三" in result
    assert "> **图中文字**：李 四" in result
    assert result.index("图中文字") > result.index("| 李四 |")
    assert result.index("专家意见正文") > result.index("> **图中文字**：李 四")


def test_table_at_end_of_document_still_flushes_annotations():
    markdown = "| 姓名 | 签名 |\n| --- | --- |\n| 张三 | <!-- image --> |"

    result = document_parser._inject_picture_texts(
        markdown, ["picture_1.png"], {"picture_1.png": "> **图中文字**：张 三"}
    )

    assert result.startswith("| 姓名 | 签名 |\n| --- | --- |\n| 张三 | ![picture_1]")
    assert result.index("[//]: # (picture: picture_1.png)") > result.index("| 张三 |")


def test_standalone_picture_text_stays_inline():
    markdown = "正文\n\n<!-- image -->\n\n后文\n"

    result = document_parser._inject_picture_texts(
        markdown, ["picture_1.png"], {"picture_1.png": "> **图中文字**：图内文字"}
    )

    assert "![picture_1](picture_1.png)\n\n> **图中文字**：图内文字" in result


def test_placeholders_without_saved_images_are_removed():
    result = document_parser._inject_picture_texts("a\n<!-- image -->\nb\n", [], {})

    assert "<!-- image -->" not in result
    assert "a\n\nb" in result
