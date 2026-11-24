"""问答对文档（向导里「问答对文档」那条路）的测试。

覆盖三件事：
1. 解析：txt 的两种写法、Excel 的表头与多 sheet、CSV、认不出来时的报错；
2. 分块：一组问答一块，超长的一组切开后每片都还带着问题；
3. 全链路：解析 → 分块 → 向量化 → 写库，用假的向量服务与假的向量库把
   「写进去的行」逐字段核对一遍。
"""
import tempfile
from pathlib import Path

import pytest

from app.services import qa_document
from app.services.qa_document import QaPair


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _write_xlsx(tmp_path: Path, sheets: dict[str, list[list[object]]]) -> Path:
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    path = tmp_path / "faq.xlsx"
    workbook.save(path)
    return path


# ── txt ───────────────────────────────────────────────────────────────


def test_txt_tab_separated_lines(tmp_path):
    """一行一组，Tab 分隔（从 Excel 复制粘贴过来最常见）。"""
    path = _write(
        tmp_path,
        "faq.txt",
        "整机保修期是多久\t整机 12 个月，主要部件 24 个月。\n"
        "上门维修要等多久\t城区 24 小时，郊区 48 小时。\n",
    )
    pairs = qa_document.parse_qa_pairs(path)
    assert [p.question for p in pairs] == ["整机保修期是多久", "上门维修要等多久"]
    assert pairs[0].answer.startswith("整机 12 个月")
    assert pairs[0].location == "第 1 行"


def test_txt_pipe_lines_and_header_row_is_skipped(tmp_path):
    """竖线分隔也认，且「问题|答案」这种表头行不会被当成一组问答。"""
    path = _write(tmp_path, "faq.txt", "问题|答案\n能退货吗|七天无理由退换。\n")
    pairs = qa_document.parse_qa_pairs(path)
    assert len(pairs) == 1
    assert pairs[0].question == "能退货吗"


def test_txt_multiline_form_keeps_continued_answer_lines(tmp_path):
    """多行式：答案换行续写要并进同一组，下一个 Q 才收上一组。"""
    path = _write(
        tmp_path,
        "faq.txt",
        "Q: 保修期怎么算？\nA: 整机 12 个月，主要部件 24 个月，\n都从开票日期起算。\n\n"
        "Q: 可以上门维修吗？\nA: 城区 24 小时内上门。\n",
    )
    pairs = qa_document.parse_qa_pairs(path)
    assert len(pairs) == 2
    assert pairs[0].answer == "整机 12 个月，主要部件 24 个月，\n都从开票日期起算。"
    assert pairs[1].question == "可以上门维修吗？"


def test_txt_chinese_markers_are_recognized(tmp_path):
    """「问：/答：」也算标记——中文文档里比 Q/A 更常见。"""
    path = _write(tmp_path, "faq.txt", "问：怎么开发票？\n答：在订单详情里申请开具。\n")
    pairs = qa_document.parse_qa_pairs(path)
    assert pairs[0].question == "怎么开发票？"
    assert pairs[0].answer == "在订单详情里申请开具。"


def test_txt_question_without_answer_is_skipped(tmp_path):
    """只有问题没有答案的行不产块（记一条日志），但不能把别的组带坏。"""
    path = _write(
        tmp_path,
        "faq.txt",
        "Q: 这组没有答案\n\nQ: 这组有答案\nA: 有。\n",
    )
    pairs = qa_document.parse_qa_pairs(path)
    assert [p.question for p in pairs] == ["这组有答案"]


def test_txt_without_any_pair_raises_with_actionable_message(tmp_path):
    """认不出问答结构时必须报错，而且要告诉用户该怎么写。"""
    path = _write(tmp_path, "plain.txt", "这是一份普通说明文档。\n第二行还是正文。\n")
    with pytest.raises(ValueError) as excinfo:
        qa_document.parse_qa_pairs(path)
    message = str(excinfo.value)
    assert "没有从这份文件里识别出问答对" in message
    assert "问题：" in message and "答案：" in message and "Excel" in message


# ── Excel / CSV ───────────────────────────────────────────────────────


def test_xlsx_reads_two_columns_and_skips_header(tmp_path):
    path = _write_xlsx(
        tmp_path,
        {"Sheet1": [["问题", "答案"], ["保修多久", "12 个月"], ["怎么退", "七天无理由"]]},
    )
    pairs = qa_document.parse_qa_pairs(path)
    assert [p.question for p in pairs] == ["保修多久", "怎么退"]
    # 单 sheet 时 section 留空，不给每个块挂一个多余的标签
    assert pairs[0].section == ""


def test_xlsx_reads_every_sheet_and_labels_them(tmp_path):
    """多 sheet 全部读，section 记表名——检索结果里能看出数据来自哪张表。"""
    path = _write_xlsx(
        tmp_path,
        {
            "售后": [["问题", "答案"], ["保修多久", "12 个月"]],
            "物流": [["问题", "答案"], ["几天到", "顺丰次日达"]],
        },
    )
    pairs = qa_document.parse_qa_pairs(path)
    assert [(p.section, p.question) for p in pairs] == [("售后", "保修多久"), ("物流", "几天到")]


def test_xlsx_without_header_still_reads(tmp_path):
    """没有表头行也要能读——很多人直接两列数据。"""
    path = _write_xlsx(tmp_path, {"Sheet1": [["保修多久", "12 个月"]]})
    pairs = qa_document.parse_qa_pairs(path)
    assert pairs[0].question == "保修多久"


def test_xlsx_skips_rows_missing_half_the_pair(tmp_path):
    """只有一半内容的行跳过，不影响其它行。"""
    path = _write_xlsx(
        tmp_path,
        {"Sheet1": [["问题", "答案"], ["保修多久", "12 个月"], ["只有问题", None], [None, "只有答案"]]},
    )
    pairs = qa_document.parse_qa_pairs(path)
    assert [p.question for p in pairs] == ["保修多久"]


def test_csv_reads_like_a_table(tmp_path):
    path = _write(tmp_path, "faq.csv", "问题,答案\n保修多久,12 个月\n怎么退,七天无理由\n")
    pairs = qa_document.parse_qa_pairs(path)
    assert [p.question for p in pairs] == ["保修多久", "怎么退"]


def test_numeric_cells_are_written_without_trailing_zero(tmp_path):
    """Excel 里存成数字的单元格读出来是浮点，要写成「12」而不是「12.0」。"""
    path = _write_xlsx(tmp_path, {"Sheet1": [["问题", "答案"], ["保修月数", 12.0]]})
    assert qa_document.parse_qa_pairs(path)[0].answer == "12"


# ── 切块 ──────────────────────────────────────────────────────────────


def test_chunk_pairs_is_one_chunk_per_pair():
    """一组问答一块：问题与答案必须落在同一块里。"""
    pairs = [QaPair(question="能退吗", answer="七天无理由。")]
    chunks = qa_document.chunk_pairs(pairs)
    assert len(chunks) == 1
    assert "能退吗" in chunks[0].text and "七天无理由" in chunks[0].text
    assert chunks[0].text.startswith("Q: ")


def test_chunk_pairs_splits_an_over_long_pair_and_repeats_the_question():
    """超长的一组按句子切开，但每一片都重复问题——只写着答案的一片看不懂在答什么。"""
    pairs = [QaPair(question="超长答案怎么切", answer="减速器扭矩核算与轴承选型说明。" * 300)]
    chunks = qa_document.chunk_pairs(pairs)
    assert len(chunks) > 1
    for chunk in chunks:
        assert chunk.text.startswith("Q: 超长答案怎么切")
        assert len(chunk.text) <= qa_document.QA_MAX_PAIR_CHARS
    assert [c.index for c in chunks] == list(range(len(chunks)))


def test_chunk_pairs_keeps_sheet_as_section():
    pairs = [QaPair(question="几天到", answer="次日达", section="物流")]
    assert qa_document.chunk_pairs(pairs)[0].section == "物流"


def test_options_from_config_accepts_qa_marker():
    assert qa_document.options_from_config({"contentFormat": "qa"})
    assert qa_document.options_from_config({"contentFormat": " QA "})
    assert not qa_document.options_from_config({"contentFormat": "document"})
    assert not qa_document.options_from_config({})


# ── 全链路：解析 → 分块 → 向量化 → 入库 ────────────────────────────────


class _FakeMilvus:
    """只记下被写入的行，不做真连接。

    签名必须跟 `app.services.milvus_client` 保持一致：集合是按**向量维度**分档
    的（不同知识库选了不同维度的 embedding 模型，各自写进按维度分开的集合），
    所以 `ensure_collection` / `delete_by_task` 都多带一个 dim 参数。
    """

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.deleted: list[str] = []
        self.ensured_dims: list[int | None] = []
        self.collection = "test_collection"

    def ensure_collection(self, dim: int | None = None) -> str:
        self.ensured_dims.append(dim)
        return self.collection

    def delete_by_task(
        self,
        task_id: str,
        dim: int | None = None,
        media_types: list[str] | None = None,
    ) -> None:
        # 导入路径知道自己刚写的是哪一档，删除时会把维度一起带上；
        # media_types 是「只清自己那一类」的限定（音视频与文档共用一个集合，
        # 不带限定会把同任务里别的媒体类型的行也删掉）。假实现必须跟
        # milvus_client.delete_by_task 的签名保持一致，否则真机会 TypeError。
        self.deleted.append(task_id)

    def insert_rows(self, rows: list[dict]) -> int:
        self.rows.extend(rows)
        return len(rows)

    def insert_rows_with_ids(self, rows: list[dict]) -> list[int]:
        self.rows.extend(rows)
        return list(range(1, len(rows) + 1))


@pytest.fixture()
def fake_pipeline(monkeypatch):
    """把向量服务与向量库换成假的，其余走真实代码路径。"""
    from app.services import document_indexer

    fake = _FakeMilvus()
    embedded: list[list[str]] = []

    def fake_embed(texts, config=None):
        embedded.append(list(texts))
        # 维度随便给，只要条数与分块数一致（真实实现会校验这一点）
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(document_indexer, "is_configured", lambda *_a, **_k: True)
    # 文档索引走 embedding_router（按模型来源分流），不是直接调 embedding_client
    monkeypatch.setattr(document_indexer.embedding_router, "embed_texts", fake_embed)
    monkeypatch.setattr(document_indexer.milvus_client, "ensure_collection", fake.ensure_collection)
    monkeypatch.setattr(document_indexer.milvus_client, "delete_by_task", fake.delete_by_task)
    monkeypatch.setattr(document_indexer.milvus_client, "insert_rows_with_ids", fake.insert_rows_with_ids)
    return fake, embedded


def test_full_chain_from_txt_to_vector_store(tmp_path, fake_pipeline):
    """走真实的 parse_document + index_markdown，只在最外面两处（向量服务、向量库）打桩。"""
    from app.services import document_parser, document_indexer

    fake, embedded = fake_pipeline
    source = _write(
        tmp_path,
        "售后 FAQ.txt",
        "问题|答案\n整机保修期是多久|整机 12 个月，主要部件 24 个月。\n怎么退货|七天无理由退换。\n",
    )
    result = document_parser.parse_document(
        source, tmp_path / "out", {"contentFormat": "qa"}
    )
    assert len(result.qa_pairs) == 2
    assert result.markdown.startswith("# 问答对")

    outcome = document_indexer.index_markdown(
        kb_id=7,
        task_id="task-1",
        filename=source.name,
        markdown=result.markdown,
        config={"contentFormat": "qa"},
        qa_pairs=result.qa_pairs,
    )

    assert outcome.chunk_count == 2
    assert fake.deleted == ["task-1"]
    # 集合按**实际**向量长度分档（假向量是 3 维），不是配置里的维度
    assert fake.ensured_dims == [3]
    assert [row["text"] for row in fake.rows] == [
        "Q: 整机保修期是多久\nA: 整机 12 个月，主要部件 24 个月。",
        "Q: 怎么退货\nA: 七天无理由退换。",
    ]
    assert [row["chunk_index"] for row in fake.rows] == [0, 1]
    assert {row["media_type"] for row in fake.rows} == {"document"}
    assert {row["content_kind"] for row in fake.rows} == {"text"}
    assert {row["kb_id"] for row in fake.rows} == {7}
    assert all(row["vector"] == [0.1, 0.2, 0.3] for row in fake.rows)
    # 向量化是一次批量调用，不是一条一条调
    assert embedded == [[row["text"] for row in fake.rows]]


def test_full_chain_from_xlsx_keeps_sheet_as_section(tmp_path, fake_pipeline):
    from app.services import document_parser, document_indexer

    fake, _ = fake_pipeline
    source = _write_xlsx(
        tmp_path,
        {
            "售后": [["问题", "答案"], ["保修多久", "12 个月"]],
            "物流": [["问题", "答案"], ["几天到", "次日达"]],
        },
    )
    result = document_parser.parse_document(source, tmp_path / "out", {"contentFormat": "qa"})
    document_indexer.index_markdown(
        kb_id=1, task_id="t2", filename=source.name,
        markdown=result.markdown, config={"contentFormat": "qa"}, qa_pairs=result.qa_pairs,
    )
    assert [row["section"] for row in fake.rows] == ["售后", "物流"]


def test_qa_marker_rejects_a_non_qa_extension(tmp_path):
    """选了「问答对文档」却传 PDF：明确报错，不静默按普通文档解析。"""
    from app.services import document_parser

    pdf = tmp_path / "手册.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    with pytest.raises(ValueError) as excinfo:
        document_parser.parse_document(pdf, tmp_path / "out", {"contentFormat": "qa"})
    assert "问答对文档" in str(excinfo.value)
    assert ".pdf" in str(excinfo.value)


def test_qa_marker_absent_keeps_the_normal_path(tmp_path):
    """没选「问答对文档」时，同一份 txt 仍按普通纯文本解析（内容原样进正文）。"""
    from app.services import document_parser

    source = _write(tmp_path, "notes.txt", "这是一份普通说明文档。\n")
    result = document_parser.parse_document(source, tmp_path / "out", {})
    assert result.qa_pairs == []
    assert result.markdown.strip() == "这是一份普通说明文档。"


def test_content_format_passes_the_config_contract():
    """contentFormat 必须登记在能力清单里，否则接口层会把它当不支持的键拒掉。"""
    from app.services import import_capabilities

    assert import_capabilities.validate_file_config({"contentFormat": "qa"}) == {
        "contentFormat": "qa"
    }
    keys = {item["key"] for item in import_capabilities.import_capabilities()}
    assert "contentFormat" in keys
    with pytest.raises(ValueError):
        import_capabilities.validate_file_config({"contentFormat": "qa", "不认识": 1})
