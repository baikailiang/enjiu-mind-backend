"""Validate the optional PowerShell action manifest without executing its source."""

from __future__ import annotations

import json
import re
from typing import Any

ACTION_FILE = "actions.json"
MAX_MANIFEST_BYTES = 256 * 1024
ACTION_ID = re.compile(r"[a-z][a-z0-9_-]{1,39}")


def _text(value: Any, limit: int) -> bool:
    return (
        isinstance(value, str) and bool(value.strip()) and "\0" not in value
        and len(value.strip().encode("utf-16-le")) // 2 <= limit
    )


def _validate_value(value: Any) -> None:
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > 4096:
        raise ValueError("脚本动作样例的 JSON 不能超过 4 KiB")


def validate_skill_actions(raw: bytes) -> None:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("技能动作清单不能超过 256 KiB")
    actions = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(actions, list) or len(actions) > 4:
        raise ValueError("每项技能最多包含 4 个脚本动作")
    ids: set[str] = set()
    for action in actions:
        if not isinstance(action, dict):
            raise ValueError("脚本动作格式无效")
        action_id = action.get("id")
        if not _text(action_id, 40) or not ACTION_ID.fullmatch(action_id.strip()) or action_id.strip() in ids:
            raise ValueError("脚本动作编号无效或重复")
        ids.add(action_id.strip())
        if "language" in action and action["language"] not in ("javascript", "powershell"):
            raise ValueError("脚本动作语言仅支持 javascript 或 powershell")
        for name, limit in (("description", 300), ("input", 600), ("output", 600), ("script", 12000)):
            if not _text(action.get(name), limit):
                raise ValueError(f"脚本动作的 {name} 为空或过长")
        cases = action.get("cases")
        if not isinstance(cases, list) or not 1 <= len(cases) <= 3:
            raise ValueError("脚本动作需提供 1 到 3 项测试样例")
        for case in cases:
            if not isinstance(case, dict) or "input" not in case or "expected" not in case:
                raise ValueError("脚本动作测试样例缺少输入或预期结果")
            _validate_value(case["input"])
            _validate_value(case["expected"])
