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
from app.models.agent_task import AgentTask, AgentTaskEvent
from app.services import agent_task_service as svc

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


# ---------------------------------------------------------------- 出站出口


def _task() -> AgentTask:
    task = AgentTask()
    task.id = 1
    task.title = "测试任务"
    task.input_text = "处理文件"
    task.status = "completed"
    task.permission_mode = "default"
    task.result_text = f"已生成 {WORKSPACE}\\结果.md"
    task.error_message = f"写入失败：{WORKSPACE}\\tmp.log"
    task.plan_json = json.dumps(
        [{"id": "s1", "title": f"读取 {WORKSPACE}\\a.csv"}], ensure_ascii=False
    )
    task.tools_json = json.dumps(
        [{"id": "t1", "name": "read_file", "summary": f"{WORKSPACE}\\b.txt"}],
        ensure_ascii=False,
    )
    task.usage_json = "{}"
    task.pending_input_json = json.dumps(
        {"kind": "ask", "question": f"是否写入 {WORKSPACE}\\c.md"}, ensure_ascii=False
    )
    task.turn_index = 0
    return task


def test_serialize_redacts_all_outbound_fields() -> None:
    out = svc.serialize(_task())
    assert out["result"] == "已生成 工作区/结果.md"
    assert out["error"] == "写入失败：工作区/tmp.log"
    assert out["plan"][0]["title"] == "读取 工作区/a.csv"
    assert out["tools"][0]["summary"] == "工作区/b.txt"
    assert out["pending_input"]["question"] == "是否写入 工作区/c.md"
    # 整份响应不应残留工作区绝对路径
    assert "agent-engine" not in json.dumps(out, ensure_ascii=False)


def test_serialize_event_redacts_payload() -> None:
    """SSE 是流式主通道，payload 必须同样清洗。"""
    event = AgentTaskEvent()
    event.id = 7
    event.type = "assistant.message"
    event.payload_json = json.dumps(
        {"text": f"正在处理 {WORKSPACE}\\d.md", "delta": "..."}, ensure_ascii=False
    )
    out = svc.serialize_event(event)
    assert out["payload"]["text"] == "正在处理 工作区/d.md"
    assert out["payload"]["delta"] == "..."


def test_serialize_artifact_keeps_basename() -> None:
    class _Artifact:
        id = 5
        name = f"{WORKSPACE}\\报告.docx"
        kind = "docx"
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        size_bytes = 10
        created_at = None

    out = svc.serialize_artifact(_Artifact())  # type: ignore[arg-type]
    assert out["name"] == "报告.docx"
