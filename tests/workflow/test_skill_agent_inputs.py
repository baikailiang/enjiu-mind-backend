"""Agent 读取上传输入文件：文本、文档提取、图片描述与缺视觉模型降级。"""
from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from app.core.workflow_engine import input_understanding
from app.core.workflow_engine.executors.base import TokenUsage
from app.core.workflow_engine.executors.llm import LlmConfig
from app.core.workflow_engine.executors.skill_agent import runner as agent_runner
from app.core.workflow_engine.executors.skill_agent.loop import AgentOutcome
from app.core.workflow_engine.executors.skill_agent.tools import SkillToolbox
from app.core.workflow_engine.sandbox_types import SandboxInputFile
from app.services import sandbox_service, vlm_client
from tests.workflow.test_executors import build_ctx, build_node

_CFG = LlmConfig(provider="qwen", model="qwen-plus", api_base="https://x/v1", api_key="k")


def _meta(name: str, kind: str, content_type: str, size: int) -> dict:
    return {
        "asset_id": 1,
        "kind": kind,
        "name": name,
        "content_type": content_type,
        "size": size,
        "path": f"/workspace/inputs/{name}",
    }


def _toolbox(*, name: str, data: bytes, kind: str, content_type: str, tenant_id=1):
    manifest = {"doc": _meta(name, kind, content_type, len(data))}
    return SkillToolbox(
        {},
        scripts_enabled=False,
        session_factory=None,
        deadline=time.monotonic() + 30,
        input_files=[
            SandboxInputFile(
                name=name, data=data, asset_id=1, kind=kind, content_type=content_type
            )
        ],
        input_manifest=manifest,
        tenant_id=tenant_id,
    )


@pytest.mark.asyncio
async def test_input_tools_list_and_read_text():
    toolbox = _toolbox(
        name="说明.txt", data="正文-MARKER".encode("utf-8"),
        kind="document", content_type="text/plain; charset=utf-8",
    )
    names = [tool["function"]["name"] for tool in toolbox.definitions()]
    assert "list_input_files" in names and "read_input_file" in names
    assert "run_skill_script" not in names

    listed = await toolbox.execute("list_input_files", {})
    assert listed.ok and listed.payload["count"] == 1
    item = listed.payload["files"][0]
    assert item["name"] == "doc"
    assert item["read_mode"] == "text"
    assert "content" not in item

    read = await toolbox.execute("read_input_file", {"name": "doc"})
    assert read.ok, read.payload
    assert read.payload["method"] == "text"
    assert read.payload["content"] == "正文-MARKER"
    assert read.payload["path"] == "/workspace/inputs/说明.txt"


@pytest.mark.asyncio
async def test_read_input_document_uses_extractor(monkeypatch):
    toolbox = _toolbox(
        name="方案.pdf", data=b"%PDF-1.4 fake", kind="document",
        content_type="application/pdf",
    )

    monkeypatch.setattr(
        input_understanding, "extract_document_text",
        lambda data, ext: f"提取正文 {ext}",
    )
    read = await toolbox.execute("read_input_file", {"path": "/workspace/inputs/方案.pdf"})
    assert read.ok, read.payload
    assert read.payload["method"] == "document_text"
    assert read.payload["content"] == "提取正文 .pdf"


@pytest.mark.asyncio
async def test_read_input_image_uses_vision_model(monkeypatch):
    toolbox = _toolbox(
        name="截图.png", data=b"\x89PNG\r\n\x1a\nfake", kind="image",
        content_type="image/png",
    )

    monkeypatch.setattr(
        input_understanding, "describe_image",
        lambda data, content_type, *, tenant_id: ("图片里有一个红色方块", "vision-default"),
    )
    read = await toolbox.execute("read_input_file", {"name": "doc"})
    assert read.ok, read.payload
    assert read.payload["method"] == "vlm_description"
    assert read.payload["model"] == "vision-default"
    assert "红色方块" in read.payload["content"]


@pytest.mark.asyncio
async def test_missing_vision_model_is_a_tool_error_not_node_failure(monkeypatch):
    toolbox = _toolbox(
        name="截图.png", data=b"\x89PNG\r\n\x1a\nfake", kind="image",
        content_type="image/png",
    )

    def _no_vlm(*args, **kwargs):
        raise input_understanding.InputUnderstandingError(
            "未配置视觉模型，无法描述上传的图片",
            suggestion="到模型中心 → 视觉理解登记模型",
        )

    monkeypatch.setattr(input_understanding, "describe_image", _no_vlm)
    read = await toolbox.execute("read_input_file", {"name": "doc"})
    assert read.ok is False
    assert "未配置视觉模型" in read.payload["error"]
    assert "模型中心" in read.payload["suggestion"]


@pytest.mark.asyncio
async def test_read_input_rejects_unknown_paths():
    toolbox = _toolbox(
        name="a.txt", data=b"x", kind="document", content_type="text/plain",
    )
    read = await toolbox.execute("read_input_file", {"path": "/workspace/inputs/other.txt"})
    assert read.ok is False
    assert "没有这个上传文件路径" in read.payload["error"]


def test_system_prompt_lists_input_metadata_but_not_content(monkeypatch):
    text = agent_runner._system_prompt(
        "技能",
        "说明",
        {},
        scripts_enabled=False,
        input_manifest={"doc": _meta("方案.pdf", "document", "application/pdf", 10)},
    )
    assert "# 上传的输入文件" in text
    assert "/workspace/inputs/方案.pdf" in text
    assert "文档提取" in text
    assert "正文-MARKER" not in text


@pytest.mark.asyncio
async def test_runner_passes_input_tools_and_metadata(monkeypatch):
    monkeypatch.setattr(agent_runner, "_resolve_cfg", lambda *a, **k: _CFG)
    captured = {}

    async def fake_run_agent(**kwargs):
        captured.update(kwargs)
        return AgentOutcome(
            text="答案", steps=[], usage=TokenUsage(1, 2), turns=1,
            finish_reason="stop", sandbox_id=None,
        )

    monkeypatch.setattr(agent_runner, "run_agent", fake_run_agent)

    node = build_node("skill", "tool_call", {"timeout": 60, "max_steps": 3})
    ctx = build_ctx(node)
    ctx.tenant_id = 1
    files = [SandboxInputFile("说明.txt", b"hello", asset_id=1, kind="document")]
    manifest = {"doc": _meta("说明.txt", "document", "text/plain", 5)}

    result = await agent_runner.run_skill_agent(
        ctx,
        skill_id=1,
        skill_name="测试技能",
        files={},
        body="说明",
        script_count=0,
        scripts_enabled=False,
        input_text="阅读文件",
        input_files=files,
        input_manifest=manifest,
    )

    tool_names = [tool["function"]["name"] for tool in captured["tools"]]
    assert "list_input_files" in tool_names
    assert "read_input_file" in tool_names
    assert "/workspace/inputs/说明.txt" in captured["system_prompt"]
    assert result.metadata["inputs"]["input_file_count"] == 1
    assert result.metadata["inputs"]["input_file_names"] == ["doc"]


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 30, 30)).save(buffer, "PNG")
    return buffer.getvalue()


def test_missing_vision_model_is_reported_by_helper():
    with pytest.raises(input_understanding.InputUnderstandingError) as exc:
        input_understanding.describe_image(
            _png_bytes(), "image/png", tenant_id=999_999_999
        )
    assert "未配置视觉模型" in str(exc.value)
    assert "模型中心" in exc.value.suggestion


def test_describe_image_uses_default_vision_model_and_converts_webp(monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 120, 220)).save(buffer, "WEBP")
    webp = buffer.getvalue()
    captured = {}

    monkeypatch.setattr(
        input_understanding,
        "_default_vlm",
        lambda tenant_id: input_understanding._VlmChoice(
            name="视觉模型",
            vendor="qwen",
            model_name="qwen-vl-test",
            api_base="https://vision.example.com/v1",
            api_key="test-key",
        ),
    )

    def fake_describe(paths, **kwargs):
        captured.update(paths=list(paths), kwargs=kwargs)
        assert paths[0].suffix == ".png"
        assert paths[0].read_bytes().startswith(b"\x89PNG")
        return "一张蓝色方块图片"

    monkeypatch.setattr(vlm_client, "describe_frames", fake_describe)
    text, model_name = input_understanding.describe_image(
        webp, "image/webp", tenant_id=1
    )
    assert text == "一张蓝色方块图片"
    assert model_name == "视觉模型"
    assert captured["kwargs"]["vendor"] == "qwen"
    assert captured["kwargs"]["model"] == "qwen-vl-test"
    assert captured["kwargs"]["record"].api_key == "test-key"


@pytest.mark.asyncio
async def test_agent_session_writes_input_files_and_manifest(monkeypatch):
    entries = []

    class _Files:
        async def write_files(self, items):
            entries.extend(items)

    fake = SimpleNamespace(
        id="sb-input",
        files=_Files(),
        destroy=lambda: _noop(),
    )

    async def _noop():
        return None

    async def fake_create(*args, **kwargs):
        return fake

    monkeypatch.setattr(sandbox_service, "is_configured", lambda: True)
    monkeypatch.setattr(sandbox_service, "_create_sandbox", fake_create)

    manifest = {"doc": _meta("a.txt", "document", "text/plain", 4)}
    async with sandbox_service.open_session(
        {},
        timeout=10,
        input_files=[SandboxInputFile("a.txt", b"data", asset_id=1, kind="document")],
        input_manifest=manifest,
    ):
        pass

    by_path = {entry.path: entry.data for entry in entries}
    assert by_path["/workspace/inputs/a.txt"] == b"data"
    assert json.loads(by_path["/workspace/inputs/manifest.json"].decode("utf-8"))["doc"][
        "path"
    ] == "/workspace/inputs/a.txt"

