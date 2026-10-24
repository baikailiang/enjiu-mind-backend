"""OpenSandbox 隔离执行接入测试：路径校验、code/skill 分支路由。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.code import CodeExecutor
from app.core.workflow_engine.executors.tool_call import ToolCallExecutor
from app.services import sandbox_service
from app.services.sandbox_service import SandboxRunResult
from tests.workflow.test_executors import build_ctx, build_node


def test_script_path_validation_and_interpreter():
    files = {"scripts/main.py": b"print('ok')", "references/a.md": b"x"}
    path, interpreter = sandbox_service.validate_script_files(files, "scripts/main.py")
    assert path == "scripts/main.py"
    assert interpreter == "python3"

    with pytest.raises(ClassifiedError) as exc_info:
        sandbox_service.validate_script_files(files, "../outside.py")
    assert exc_info.value.code == ErrorCode.SANDBOX_CONFIG_ERROR

    with pytest.raises(ClassifiedError) as exc_info:
        sandbox_service.validate_script_files(files, "references/a.md")
    assert exc_info.value.code == ErrorCode.SKILL_SCRIPT_NOT_FOUND


@pytest.mark.asyncio
async def test_code_executor_routes_to_sandbox(monkeypatch):
    monkeypatch.setattr(settings, "CODE_EXECUTION_BACKEND", "opensandbox")

    async def fake_run_files(files, command, **kwargs):
        assert "runner.py" in files
        assert "payload.json" in files
        assert "python3" in command
        return SandboxRunResult(
            stdout='print log\n__WF_RESULT__\n{"ok": true, "result": {"v": 7}}',
            stderr="",
            exit_code=0,
            duration_ms=12,
            sandbox_id="sb-test",
        )

    monkeypatch.setattr(sandbox_service, "run_files", fake_run_files)

    node = build_node(
        "code_1",
        "code",
        {
            "language": "python3",
            "code": "def main(variables):\n    return {'v': 7}\n",
            "outputs": [{"name": "v", "type": "number"}],
            "timeout": 30,
        },
    )
    result = await CodeExecutor().execute(build_ctx(node))
    assert result.outputs == {"v": 7}
    assert result.metadata["execution_backend"] == "opensandbox"
    assert result.metadata["sandbox_id"] == "sb-test"
    assert "print log" in result.metadata["logs"]


class _FakeSession:
    def __init__(self, objects):
        self._objects = objects

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, model, ident):
        return self._objects.get((getattr(model, "__name__", ""), ident))


@pytest.mark.asyncio
async def test_skill_script_routes_to_sandbox(monkeypatch):
    from app.models.skill_pack import SKILL_STATUS_ENABLED

    pack = SimpleNamespace(
        id=43,
        tenant_id=1,
        name="weekly-report-pro",
        display_name="周报生成",
        status=SKILL_STATUS_ENABLED,
        script_count=1,
        scripts_enabled=True,
        storage_prefix=None,
    )
    monkeypatch.setattr(
        "app.db.session.SessionLocal",
        lambda: _FakeSession({("SkillPack", 43): pack}),
    )
    monkeypatch.setattr(settings, "SKILL_SCRIPT_ENABLED", True)
    monkeypatch.setattr(
        "app.services.skill_pack_service.load_pack_files",
        lambda db, pack: {"scripts/main.py": b"print('ok')"},
    )
    seen = {}

    async def fake_run_files(files, command, **kwargs):
        seen.update(files=files, command=command, kwargs=kwargs)
        return SandboxRunResult(
            stdout="脚本输出",
            stderr="",
            exit_code=0,
            duration_ms=20,
            sandbox_id="sb-skill",
        )

    monkeypatch.setattr(sandbox_service, "run_files", fake_run_files)
    node = build_node(
        "skill_1",
        "tool_call",
        {
            "source": "skill",
            "execution_mode": "script",
            "skill_id": 43,
            "script_path": "scripts/main.py",
            "script_args": "-",
            "input": "本周完成联调",
            "timeout": 30,
        },
    )
    ctx = build_ctx(node)
    ctx.tenant_id = 1

    result = await ToolCallExecutor().execute(ctx)
    assert result.outputs["text"] == "脚本输出"
    assert result.outputs["source"] == "skill"
    assert result.outputs["structured"]["sandbox_id"] == "sb-skill"
    assert result.metadata["inputs"]["execution_mode"] == "script"
    assert result.metadata["execution_backend"] == "opensandbox"
    assert "/workspace/scripts/main.py" in seen["command"]
    assert "-" in seen["command"]
    assert seen["kwargs"]["input_text"] == "本周完成联调"


@pytest.mark.asyncio
async def test_skill_script_disabled_is_rejected(monkeypatch):
    from app.models.skill_pack import SKILL_STATUS_ENABLED

    pack = SimpleNamespace(
        id=43,
        tenant_id=1,
        name="weekly-report-pro",
        display_name="周报生成",
        status=SKILL_STATUS_ENABLED,
        script_count=1,
        scripts_enabled=False,
        storage_prefix=None,
    )
    monkeypatch.setattr(
        "app.db.session.SessionLocal",
        lambda: _FakeSession({("SkillPack", 43): pack}),
    )
    monkeypatch.setattr(settings, "SKILL_SCRIPT_ENABLED", True)
    node = build_node(
        "skill_1",
        "tool_call",
        {
            "source": "skill",
            "execution_mode": "script",
            "skill_id": 43,
            "script_path": "scripts/main.py",
            "input": "x",
        },
    )
    ctx = build_ctx(node)
    ctx.tenant_id = 1
    with pytest.raises(ClassifiedError) as exc_info:
        await ToolCallExecutor().execute(ctx)
    assert exc_info.value.code == ErrorCode.SKILL_SCRIPT_DISABLED
