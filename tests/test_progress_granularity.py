"""导入进度条粒度测试：锁定解析/向量化全程的进度上报链。

背景（2026-09-23 按 256s 真实日志校准）：87% 耗时原先都停在
「正在解析文件 10%」一个刻度上。细化后文档链的刻度为：

    10 正在初始化解析引擎（模型加载，实测 ~31s）
    15 正在解析文档正文（docling 转换，实测 ~154s 大头）
    35 文档正文解析完成
    40 正在识别配图文字（N 张）（实测 ~37s）
    43 配图文字识别完成
    45 正在分析语义边界（N 个单元）
    50 内容切分完成
    65 正在生成向量
    85 正在写入索引
    88 总结 / 92 图谱（后置任务） / 100

前端 StatusCell 直接展示 stage_message，故细化后端上报即生效（前端零改动）。
本文件用静态断言锁住链的完整性、单调性与关键文案。
"""
import re

from app.services import document_indexer, document_parser


def _progress_calls(source: str) -> list[tuple[str, int, str]]:
    """从源码里静态提取 progress("stage", pct, "msg") 调用（按出现顺序）。"""
    pattern = re.compile(
        r'progress\(\s*"(?P<stage>[a-z_]+)",\s*(?P<pct>\d+)'
        r'(?:,\s*(?P<msg>f?"[^"]*"))?', re.IGNORECASE)
    calls = []
    for match in pattern.finditer(source):
        raw = (match.group("msg") or "").strip()
        if raw.startswith("f"):
            raw = raw[1:]
        raw = raw.strip('"')
        calls.append((match.group("stage"), int(match.group("pct")), raw))
    return calls


class TestParserProgressChain:
    def test_document_branch_checkpoints_exist(self):
        calls = _progress_calls(open(
            document_parser.__file__, encoding="utf-8").read())
        stages = [(stage, pct, msg) for stage, pct, msg in calls]
        # 关键节点逐一存在（按日志实测耗时权重设置）
        assert ("parsing", 10, "正在初始化解析引擎") in stages
        assert ("parsing", 15, "正在解析文档正文") in stages
        assert ("parsing", 35, "文档正文解析完成") in stages
        assert ("ocr", 40, "正在识别配图文字（{len(image_paths)} 张）") in stages
        assert ("ocr", 43, "配图文字识别完成") in stages

    def test_parser_checkpoints_monotonic_within_document_branch(self):
        """文档主链（parsing→ocr）的刻度必须单调递增，进度条不能回跳。

        只取文档主链的四个节点（15/35/40/43）：qa 分支的 parsing 30 在
        源码顺序上靠前，但运行时与文档链互斥（问答对走单独 return），
        不参与本断言。
        """
        calls = _progress_calls(open(
            document_parser.__file__, encoding="utf-8").read())
        chain_nodes = {("parsing", 15), ("parsing", 35), ("ocr", 40), ("ocr", 43)}
        doc_chain = [pct for stage, pct, _ in calls
                     if (stage, pct) in chain_nodes]
        assert doc_chain == sorted(doc_chain), f"进度回跳：{doc_chain}"

    def test_semantic_boundary_message_carries_unit_count(self):
        """语义边界分析带上单元数：等待时可预期工作量。"""
        source = open(document_indexer.__file__, encoding="utf-8").read()
        assert re.search(
            r'progress\(\s*"chunking",\s*45,\s*f"正在分析语义边界（\{len\(texts\)\} 个单元）"\)',
            source), "语义边界的进度文案应包含单元数"


class TestFrontendZeroChange:
    def test_stage_message_is_displayed_verbatim(self):
        """前端把 stage_message 原样展示（fallback 才用阶段枚举）——
        后端细化文案无需前端改动即生效。"""
        source = open(
            "D:/react_workspace/enjiu-mind-frontend/components/knowledge/"
            "import-task-list.tsx", encoding="utf-8").read()
        assert "task.stage_message || STAGE_LABELS" in source
        # 轮询间隔内（3s）运行中任务的细化消息会自动刷新
        assert "POLL_INTERVAL" in source
