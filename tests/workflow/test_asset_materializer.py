"""上传资产物化：写入沙箱输入目录、变量元数据替换与边界校验。"""
from __future__ import annotations

import io
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from PIL import Image

from app.core.config import settings
from app.core.workflow_engine import asset_materializer
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.code import CodeExecutor
from app.core.workflow_engine.executors.tool_call import ToolCallExecutor
from app.core.workflow_engine.sandbox_types import SandboxInputFile
from app.services import sandbox_service
from app.services import workflow_input_service
from app.services.sandbox_service import SandboxRunResult
from app.services.storage import reset_storage
from tests.workflow.test_executors import build_ctx, build_node

WORKFLOW_ID = 501


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), (10, 120, 200)).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture
def mat_env(alice_env, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_LOCAL_ROOT", str(tmp_path / "storage"))
    reset_storage()
    monkeypatch.setattr(workflow_input_service, "SessionLocal", alice_env.session_factory)
    yield alice_env
    reset_storage()


def _asset(env, *, kind="document", filename="doc.txt", data=b"hello", workflow_id=WORKFLOW_ID):
    with env.session_factory() as db:
        row = workflow_input_service.store_upload(
            db,
            tenant_id=1,
            workflow_id=workflow_id,
            uploader_id=1,
            kind=kind,
            filename=filename,
            data=data,
        )
        return workflow_input_service.asset_descriptor(row)


def _code_ctx(node, *, tenant_id=1, workflow_id=WORKFLOW_ID):
    ctx = build_ctx(node)
    ctx.tenant_id = tenant_id
    ctx.workflow_id = workflow_id
    return ctx


def test_materializes_nested_values_and_dedupes(mat_env):
    doc = _asset(mat_env, filename="课程 方案.txt", data=b"course plan")
    image = _asset(mat_env, kind="image", filename="x.png", data=_png_bytes())

    variables = {
        "doc": doc,
        "nested": {"images": [image, image["ref"]]},
        "plain": {"asset_id": 999, "note": "用户业务字段"},
        "empty": "",
    }
    result = asset_materializer.materialize_code_variables(
        variables, tenant_id=1, workflow_id=WORKFLOW_ID
    )

    assert result.file_count == 2
    assert result.total_bytes == len(b"course plan") + len(_png_bytes())
    doc_value = result.value["doc"]
    assert doc_value["path"] == "/workspace/inputs/课程 方案.txt"
    assert doc_value["asset_id"] == doc["asset_id"]
    assert "ref" not in doc_value and "expires_at" not in doc_value
    assert result.value["nested"]["images"][0]["path"] == "/workspace/inputs/x.png"
    # 同一个 asset 被引用两次只写一份
    assert result.value["nested"]["images"][1]["path"] == result.value["nested"]["images"][0]["path"]
    assert result.value["plain"] == {"asset_id": 999, "note": "用户业务字段"}
    assert result.value["empty"] == ""
    assert not asset_materializer.has_asset_refs(variables["plain"])


def test_named_inputs_manifest_and_name_collisions(mat_env):
    first = _asset(mat_env, filename="same.txt", data=b"one")
    second = _asset(mat_env, filename="same.txt", data=b"two")
    manifest_asset = _asset(mat_env, filename="manifest.json", data=b"{}")

    result = asset_materializer.materialize_named_inputs(
        [
            {"name": "a", "value": first},
            {"name": "b", "value": second},
            {"name": "m", "value": manifest_asset},
            {"name": "optional", "value": ""},
        ],
        tenant_id=1,
        workflow_id=WORKFLOW_ID,
    )

    assert [item.name for item in result.files] == [
        "same.txt",
        "same_2.txt",
        "manifest_2.json",
    ]
    manifest = result.value
    assert set(manifest) == {"a", "b", "m", "optional"}
    assert manifest["a"]["path"] == "/workspace/inputs/same.txt"
    assert manifest["b"]["path"] == "/workspace/inputs/same_2.txt"
    assert manifest["m"]["path"] == "/workspace/inputs/manifest_2.json"
    assert manifest["optional"] == ""


def test_expired_and_cross_workflow_assets_are_rejected(mat_env):
    from app.models.workflow_input_asset import WfInputAsset

    doc = _asset(mat_env, filename="a.txt", data=b"x")
    with mat_env.session_factory() as db:
        row = db.get(WfInputAsset, doc["asset_id"])
        row.expires_at = datetime.now() - timedelta(minutes=1)
        db.commit()

    with pytest.raises(ClassifiedError) as exc:
        asset_materializer.materialize_code_variables(
            {"doc": doc}, tenant_id=1, workflow_id=WORKFLOW_ID
        )
    assert exc.value.code == ErrorCode.INPUT_ASSET_INVALID

    other = _asset(mat_env, filename="b.txt", data=b"y")
    with pytest.raises(ClassifiedError) as exc:
        asset_materializer.materialize_code_variables(
            {"doc": other}, tenant_id=1, workflow_id=WORKFLOW_ID + 1
        )
    assert exc.value.code == ErrorCode.INPUT_ASSET_INVALID


def test_file_count_and_total_size_limits(mat_env, monkeypatch):
    first = _asset(mat_env, filename="a.txt", data=b"1234567890")
    second = _asset(mat_env, filename="b.txt", data=b"abcdefghij")

    monkeypatch.setattr(settings, "WORKFLOW_INPUT_SANDBOX_MAX_FILES", 1)
    with pytest.raises(ClassifiedError) as exc:
        asset_materializer.materialize_code_variables(
            {"a": first, "b": second}, tenant_id=1, workflow_id=WORKFLOW_ID
        )
    assert exc.value.code == ErrorCode.SANDBOX_CONFIG_ERROR

    monkeypatch.setattr(settings, "WORKFLOW_INPUT_SANDBOX_MAX_FILES", 10)
    monkeypatch.setattr(settings, "WORKFLOW_INPUT_SANDBOX_MAX_BYTES", 5)
    with pytest.raises(ClassifiedError) as exc:
        asset_materializer.materialize_code_variables(
            {"a": first}, tenant_id=1, workflow_id=WORKFLOW_ID
        )
    assert exc.value.code == ErrorCode.SANDBOX_CONFIG_ERROR


def test_write_entries_puts_assets_under_workspace_inputs(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_INPUT_SANDBOX_MAX_FILES", 10)
    monkeypatch.setattr(settings, "WORKFLOW_INPUT_SANDBOX_MAX_BYTES", 1024)
    entries = sandbox_service._write_entries(
        {"runner.py": b"pass"},
        input_files=[SandboxInputFile("a.txt", b"data", asset_id=7, kind="document")],
        input_manifest={"doc": {"path": "/workspace/inputs/a.txt", "size": 4}},
    )
    by_path = {entry.path: entry for entry in entries}
    assert by_path["/workspace/runner.py"].mode == 644
    assert by_path["/workspace/inputs/a.txt"].data == b"data"
    assert by_path["/workspace/inputs/a.txt"].mode == 644
    manifest = json.loads(by_path["/workspace/inputs/manifest.json"].data.decode("utf-8"))
    assert manifest["doc"]["path"] == "/workspace/inputs/a.txt"

    with pytest.raises(ClassifiedError) as exc:
        sandbox_service._write_entries(
            {},
            input_files=[SandboxInputFile("manifest.json", b"x")],
            input_manifest={"a": {}},
        )
    assert exc.value.code == ErrorCode.SANDBOX_CONFIG_ERROR

    with pytest.raises(ClassifiedError) as exc:
        sandbox_service._write_entries(
            {},
            input_files=[SandboxInputFile("same.txt", b"a"), SandboxInputFile("same.txt", b"b")],
        )
    assert exc.value.code == ErrorCode.SANDBOX_CONFIG_ERROR


@pytest.mark.asyncio
async def test_code_executor_materializes_files_before_payload(mat_env, monkeypatch):
    doc = _asset(mat_env, filename="input.txt", data=b"FILE-CONTENT-MARKER")

    monkeypatch.setattr(settings, "CODE_EXECUTION_BACKEND", "opensandbox")
    captured = {}

    async def fake_run_files(files, command, **kwargs):
        captured["files"] = files
        captured["input_files"] = kwargs.get("input_files")
        return SandboxRunResult(
            stdout='__WF_RESULT__\n{"ok": true, "result": {"n": 1}}',
            stderr="",
            exit_code=0,
            duration_ms=9,
            sandbox_id="sb-asset",
        )

    monkeypatch.setattr(sandbox_service, "run_files", fake_run_files)

    node = build_node(
        "code_1",
        "code",
        {
            "language": "python3",
            "code": "def main(variables):\n    return {'n': 1}\n",
            "variables": [{"name": "doc", "value": doc}],
            "outputs": [{"name": "n", "type": "number"}],
            "timeout": 30,
        },
    )
    result = await CodeExecutor().execute(_code_ctx(node))

    assert result.outputs == {"n": 1}
    payload = json.loads(captured["files"]["payload.json"].decode("utf-8"))
    assert payload["variables"]["doc"]["path"] == "/workspace/inputs/input.txt"
    assert "FILE-CONTENT-MARKER" not in captured["files"]["payload.json"].decode("utf-8")
    assert b"FILE-CONTENT-MARKER" not in captured["files"]["payload.json"]
    assert captured["input_files"][0].data == b"FILE-CONTENT-MARKER"
    assert result.metadata["input_file_count"] == 1
    assert result.metadata["input_file_bytes"] == len(b"FILE-CONTENT-MARKER")


@pytest.mark.asyncio
async def test_code_executor_rejects_files_in_local_backend(mat_env, monkeypatch):
    doc = _asset(mat_env, filename="input.txt", data=b"x")
    monkeypatch.setattr(settings, "CODE_EXECUTION_BACKEND", "local")
    node = build_node(
        "code_1",
        "code",
        {
            "language": "python3",
            "code": "def main(variables):\n    return {}\n",
            "variables": [{"name": "doc", "value": doc}],
        },
    )
    with pytest.raises(ClassifiedError) as exc:
        await CodeExecutor().execute(_code_ctx(node))
    assert exc.value.code == ErrorCode.SANDBOX_CONFIG_ERROR


@pytest.mark.asyncio
async def test_skill_script_receives_files_and_manifest(mat_env, monkeypatch):
    from app.models.skill_pack import SKILL_STATUS_ENABLED

    class _FakeSession:
        def __init__(self, objects):
            self._objects = objects

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, model, ident):
            return self._objects.get((getattr(model, "__name__", ""), ident))

    pack = SimpleNamespace(
        id=43,
        tenant_id=1,
        name="file-skill",
        display_name="文件技能",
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
    doc = _asset(mat_env, filename="skill-input.txt", data=b"skill file content")
    captured = {}

    async def fake_run_files(files, command, **kwargs):
        captured.update(files=files, command=command, kwargs=kwargs)
        return SandboxRunResult(
            stdout="done",
            stderr="",
            exit_code=0,
            duration_ms=12,
            sandbox_id="sb-skill-file",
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
            "input": "hello stdin",
            "file_inputs": [{"name": "doc", "value": doc}],
            "timeout": 30,
        },
    )
    result = await ToolCallExecutor().execute(_code_ctx(node))

    assert result.outputs["text"] == "done"
    assert captured["kwargs"]["input_text"] == "hello stdin"
    assert captured["kwargs"]["input_files"][0].data == b"skill file content"
    assert captured["kwargs"]["input_manifest"]["doc"]["path"] == "/workspace/inputs/skill-input.txt"
    assert result.metadata["inputs"]["input_file_count"] == 1
    assert result.metadata["inputs"]["input_file_names"] == ["doc"]
    # stdin 保持原来的纯文本契约，文件内容不出现在里面
    assert "skill file content" not in captured["kwargs"]["input_text"]


def test_dsl_validates_skill_file_inputs():
    from app.core.workflow_engine.dsl import WorkflowDSLError, _validate_node_config

    node = build_node(
        "skill_1",
        "tool_call",
        {
            "source": "skill",
            "skill_id": 1,
            "execution_mode": "script",
            "script_path": "scripts/main.py",
            "file_inputs": [{"name": "doc", "value": "{{#start_1.doc#}}"}],
        },
    )
    _validate_node_config(node)

    node.data["file_inputs"] = [{"name": "doc", "value": "a"}, {"name": "doc", "value": "b"}]
    with pytest.raises(WorkflowDSLError, match="重复"):
        _validate_node_config(node)

    node.data["execution_mode"] = "agent"
    node.data.pop("script_path", None)
    node.data["file_inputs"] = [{"name": "doc", "value": "a"}]
    _validate_node_config(node)

    node.data["execution_mode"] = "llm"
    node.data["file_inputs"] = [{"name": "doc", "value": "a"}]
    with pytest.raises(WorkflowDSLError, match="仅支持脚本执行或 Agent 执行"):
        _validate_node_config(node)
