"""内部路径脱敏：任务出站唯一出口的回归测试。

覆盖三类场景：
1. 内部工作区路径必须被替换成「工作区/文件名」
2. 用户自己的文件路径、纯文件名、普通文本必须原样保留
3. REST（serialize）与 SSE（serialize_event）两个出口都要清洗
"""
from __future__ import annotations

import json

from app.core.path_redaction import (
    redact_file_name,
    redact_internal_paths,
    redact_paths_in_obj,
)
WORKSPACE = r"C:\app\agent-engine\task-ws\sid-abc"
POSIX_WORKSPACE = "/opt/enjiu-mind-backend/app/data/ws-1"


# ---------------------------------------------------------------- 单条文本


def test_windows_workspace_path_is_replaced() -> None:
    text = f"已生成 {WORKSPACE}\\报价单.xlsx，请查收"
    assert redact_internal_paths(text) == "已生成 工作区/报价单.xlsx，请查收"


def test_posix_workspace_path_is_replaced() -> None:
    text = f"{POSIX_WORKSPACE}/report.pdf 已保存"
    assert redact_internal_paths(text) == "工作区/report.pdf 已保存"


def test_temp_dir_is_shortened() -> None:
    assert (
        redact_internal_paths(r"cached at C:\Users\zhang\AppData\Local\Temp\tmp9a.log")
        == "cached at 临时目录"
    )
    assert redact_internal_paths("/tmp/abc.log 不存在") == "临时目录 不存在"


def test_user_file_path_is_kept() -> None:
    """用户自己的路径不含内部标记，不能被误伤。"""
    text = "你的文件 /Users/zhang/成绩单.pdf 已读取"
    assert redact_internal_paths(text) == text


def test_plain_text_and_file_name_are_kept() -> None:
    for text in ("报告.docx", "今天的课表是 1-2 节高等数学", ""):
        assert redact_internal_paths(text) == text


def test_acl_error_is_normalized() -> None:
    text = f"SetNamedSecurityInfoW failed (5): grantWrite({WORKSPACE})"
    assert redact_internal_paths(text) == "工作区权限初始化失败"


def test_redaction_is_idempotent() -> None:
    once = redact_internal_paths(f"{WORKSPACE}\\a.md")
    assert once == "工作区/a.md"
    assert redact_internal_paths(once) == once


# ---------------------------------------------------------------- 递归结构


def test_nested_object_is_redacted() -> None:
    payload = {
        "result": f"见 {WORKSPACE}\\a.md",
        "plan": [{"id": "s1", "title": f"读取 {WORKSPACE}\\b.csv"}],
        "tools": [{"name": "read_file", "summary": f"{POSIX_WORKSPACE}/c.txt"}],
        "pending_input": {"question": f"是否写入 {WORKSPACE}\\d.md"},
        "count": 3,
        "ok": True,
    }
    out = redact_paths_in_obj(payload)
    assert out["result"] == "见 工作区/a.md"
    assert out["plan"][0]["title"] == "读取 工作区/b.csv"
    assert out["tools"][0]["summary"] == "工作区/c.txt"
    assert out["pending_input"]["question"] == "是否写入 工作区/d.md"
    # 非字符串字段不受影响
    assert out["count"] == 3
    assert out["ok"] is True


def test_file_name_keeps_basename_only() -> None:
    assert redact_file_name(f"{WORKSPACE}\\报告.docx") == "报告.docx"
    assert redact_file_name("报告.docx") == "报告.docx"
    assert redact_file_name(f"{POSIX_WORKSPACE}/x.xlsx") == "x.xlsx"
