"""技能包 Agent 执行（第三种执行方式）的测试。

三块：
1. **循环形态**（对齐 pi）：工具调用回灌 → 直到模型不再调工具；最后一轮
   `tool_choice="none"` 强制收口；轮次用尽报 `SKILL_AGENT_MAX_STEPS`；
   基础设施连续两次失败才放弃。
2. **工具集**：路径穿越 / 二进制 / 超大文件被拒；脚本白名单与参数校验；
   沙箱会话**懒创建且只创建一次**。
3. **接线**：协议闸门（原生端点改写 / 智谱火山拒绝）、节点结果结构。
"""
from __future__ import annotations

from typing import Any, Optional

import pytest

from app.core.workflow_engine.dsl import GraphSpec, NodeSpec
from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors.base import NodeExecutionContext, TokenUsage
from app.core.workflow_engine.executors.llm import LlmConfig
from app.core.workflow_engine.executors.skill_agent import loop as agent_loop
from app.core.workflow_engine.executors.skill_agent import runner as agent_runner
from app.core.workflow_engine.executors.skill_agent import tools as agent_tools
from app.core.workflow_engine.executors.skill_agent.llm_tools import ToolCall, ToolTurn
from app.core.workflow_engine.executors.skill_agent.tools import SkillToolbox, ToolOutcome
from app.core.workflow_engine.variables import VariablePool
from app.services.sandbox_service import SandboxRunResult

_CFG = LlmConfig(provider="qwen", model="qwen-plus", api_base="https://x/v1", api_key="k")


def _ctx(data: dict[str, Any], tenant_id: int = 1):
    node = NodeSpec(id="t", type="tool_call", title="能力调用", position={"x": 0, "y": 0}, data=data)
    graph = GraphSpec(nodes={node.id: node}, edges=[], start_id=node.id, end_ids=[])
    logs: list[tuple[str, str]] = []
    ctx = NodeExecutionContext(
        run_id="run-1", tenant_id=tenant_id, node=node, graph=graph, pool=VariablePool()
    )
    ctx.emit_log = lambda level, message, *a, **k: logs.append((level, message))
    return ctx, logs


# ── 循环 ─────────────────────────────────────────────────────────────────


class _ScriptedChat:
    """按剧本返回模型回合，同时记录每次调用参数。"""

    def __init__(self, turns: list[ToolTurn]) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, cfg, messages, tools, **kwargs):
        # 存一份深拷贝，避免后续 append 影响断言
        self.calls.append({"messages": [dict(m) for m in messages], **kwargs})
        if not self.turns:
            raise AssertionError("剧本用完了，模型仍被调用")
        return self.turns.pop(0)


class _FakeToolbox:
    def __init__(self, outcomes: Optional[list[Any]] = None) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[tuple[str, dict]] = []
        self.sandbox_id = "sb-1"

    async def execute(self, name: str, arguments: dict) -> ToolOutcome:
        self.calls.append((name, arguments))
        if not self.outcomes:
            return ToolOutcome({"ok": True})
        item = self.outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _turn(content: str = "", calls: Optional[list[ToolCall]] = None, usage=(10, 5)) -> ToolTurn:
    return ToolTurn(
        content=content,
        tool_calls=list(calls or []),
        finish_reason="stop" if not calls else "tool_calls",
        usage=TokenUsage(prompt_tokens=usage[0], completion_tokens=usage[1]),
    )


async def _run_loop(chat, toolbox, *, max_steps=6, total_timeout=60.0, clock=None):
    return await agent_loop.run_agent(
        cfg=_CFG,
        skill_name="周报生成",
        system_prompt="系统提示",
        user_input="写一份周报",
        tools=toolbox.definitions() if hasattr(toolbox, "definitions") else [],
        toolbox=toolbox,
        max_steps=max_steps,
        total_timeout=total_timeout,
        emit_log=lambda *a, **k: None,
        chat=chat,
        clock=clock or (lambda: 0.0),
    )


@pytest.mark.asyncio
async def test_loop_feeds_tool_result_back_and_answers():
    chat = _ScriptedChat([
        _turn("我先跑脚本", [ToolCall(id="c1", name="run_skill_script", arguments='{"path":"scripts/a.py"}')]),
        _turn("最终答案"),
    ])
    toolbox = _FakeToolbox([ToolOutcome({"exit_code": 0, "duration_ms": 12, "stdout": "ok"})])

    outcome = await _run_loop(chat, toolbox)

    assert outcome.text == "最终答案"
    assert outcome.turns == 2
    assert [s.tool for s in outcome.steps] == ["run_skill_script"]
    assert outcome.steps[0].ok is True
    # 累积两轮的 token
    assert outcome.usage.prompt_tokens == 20
    assert outcome.usage.completion_tokens == 10
    # 第二轮请求里必须带着 assistant 的 tool_calls 与 role=tool 的结果
    second = chat.calls[1]["messages"]
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in second)
    tool_msgs = [m for m in second if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[0]["tool_call_id"] == "c1"
    assert "stdout" in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_loop_last_turn_forces_tool_choice_none():
    chat = _ScriptedChat([
        _turn("", [ToolCall(id="c1", name="list_skill_files", arguments="{}")]),
        _turn("收口答案"),
    ])
    await _run_loop(chat, _FakeToolbox([ToolOutcome({"files": []})]), max_steps=2)

    assert chat.calls[0]["tool_choice"] == "auto"
    assert chat.calls[1]["tool_choice"] == "none"


@pytest.mark.asyncio
async def test_loop_exhausted_steps_raises_max_steps():
    chat = _ScriptedChat([
        _turn("", [ToolCall(id="c1", name="list_skill_files", arguments="{}")]),
        _turn("", [ToolCall(id="c2", name="list_skill_files", arguments="{}")]),
    ])
    toolbox = _FakeToolbox([ToolOutcome({"files": []}), ToolOutcome({"files": []})])

    with pytest.raises(ClassifiedError) as exc_info:
        await _run_loop(chat, toolbox, max_steps=2)

    err = exc_info.value
    assert err.code == ErrorCode.SKILL_AGENT_MAX_STEPS
    assert err.detail["max_steps"] == 2
    assert err.usage is not None and err.usage.prompt_tokens == 20


@pytest.mark.asyncio
async def test_loop_last_turn_with_text_and_tools_uses_text():
    """最后一轮部分模型会「边答边调」：有正文就用正文收口，工具不再执行。"""
    chat = _ScriptedChat([
        _turn("", [ToolCall(id="c1", name="list_skill_files", arguments="{}")]),
        _turn("勉强的答案", [ToolCall(id="c2", name="list_skill_files", arguments="{}")]),
    ])
    toolbox = _FakeToolbox([ToolOutcome({"files": []}), ToolOutcome({"files": []})])

    outcome = await _run_loop(chat, toolbox, max_steps=2)

    assert outcome.text == "勉强的答案"
    assert len(outcome.steps) == 1
    assert len(toolbox.calls) == 1


@pytest.mark.asyncio
async def test_loop_tool_error_is_fed_back_not_raised():
    chat = _ScriptedChat([
        _turn("", [ToolCall(id="c1", name="read_skill_file", arguments='{"path":"nope.md"}')]),
        _turn("我换个方式回答"),
    ])
    toolbox = _FakeToolbox([ToolOutcome({"error": "技能包里没有这个文件"}, ok=False)])

    outcome = await _run_loop(chat, toolbox)

    assert outcome.text == "我换个方式回答"
    assert outcome.steps[0].ok is False
    tool_msg = [m for m in chat.calls[1]["messages"] if m.get("role") == "tool"][0]
    assert "没有这个文件" in tool_msg["content"]


@pytest.mark.asyncio
async def test_loop_gives_up_after_two_infra_failures():
    chat = _ScriptedChat([
        _turn("", [
            ToolCall(id="c1", name="run_skill_script", arguments='{"path":"a.py"}'),
            ToolCall(id="c2", name="run_skill_script", arguments='{"path":"b.py"}'),
        ]),
    ])
    toolbox = _FakeToolbox([
        ClassifiedError(ErrorCode.SANDBOX_UNAVAILABLE, "沙箱挂了"),
        ClassifiedError(ErrorCode.SANDBOX_UNAVAILABLE, "沙箱还是挂了"),
    ])

    with pytest.raises(ClassifiedError) as exc_info:
        await _run_loop(chat, toolbox)
    assert exc_info.value.code == ErrorCode.SANDBOX_UNAVAILABLE


@pytest.mark.asyncio
async def test_loop_budget_exhausted_raises_node_timeout():
    now = {"t": 0.0}

    def clock() -> float:
        now["t"] += 30.0
        return now["t"]

    chat = _ScriptedChat([_turn("", [ToolCall(id="c1", name="list_skill_files", arguments="{}")])])
    with pytest.raises(ClassifiedError) as exc_info:
        await _run_loop(chat, _FakeToolbox([ToolOutcome({"files": []})]), total_timeout=20.0, clock=clock)
    assert exc_info.value.code == ErrorCode.NODE_TIMEOUT


# ── 工具集 ───────────────────────────────────────────────────────────────

_FILES = {
    "SKILL.md": "# 技能\n用法说明".encode(),
    "references/guide.md": "参考".encode(),
    "scripts/gen.py": b"print('hi')",
    "assets/logo.png": b"\x89PNG\r\n",
}


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.sandbox_id = "sb-xyz"

    async def run(self, command, *, timeout, stdin=None):
        self.calls.append({"command": command, "timeout": timeout, "stdin": stdin})
        return SandboxRunResult(
            stdout="hello\n", stderr="", exit_code=0, duration_ms=7,
            sandbox_id="sb-xyz", truncated=False,
        )


def _toolbox(session=None, *, scripts_enabled=True, deadline=1e17, factory=None):
    return SkillToolbox(
        dict(_FILES),
        scripts_enabled=scripts_enabled,
        session_factory=factory or (lambda: session),
        deadline=deadline,
    )


def test_tools_definitions_hide_run_script_without_scripts():
    names = [t["function"]["name"] for t in _toolbox(scripts_enabled=False).definitions()]
    assert names == ["list_skill_files", "read_skill_file"]

    names = [t["function"]["name"] for t in _toolbox(scripts_enabled=True).definitions()]
    assert "run_skill_script" in names


@pytest.mark.asyncio
async def test_list_and_read_files():
    tb = _toolbox(scripts_enabled=False)
    listed = await tb.execute("list_skill_files", {})
    assert listed.ok and listed.payload["count"] == 4
    assert listed.payload["scripts"] == ["scripts/gen.py"]

    read = await tb.execute("read_skill_file", {"path": "SKILL.md"})
    assert read.ok and "用法说明" in read.payload["content"]


@pytest.mark.asyncio
async def test_read_file_rejects_traversal_and_binary():
    tb = _toolbox(scripts_enabled=False)
    traversal = await tb.execute("read_skill_file", {"path": "../../etc/passwd"})
    assert not traversal.ok and "非法" in traversal.payload["error"]

    binary = await tb.execute("read_skill_file", {"path": "assets/logo.png"})
    assert not binary.ok and "只能读取文本文件" in binary.payload["error"]


@pytest.mark.asyncio
async def test_read_file_rejects_oversized(monkeypatch):
    monkeypatch.setattr(agent_tools, "MAX_READ_BYTES", 8)
    tb = _toolbox(scripts_enabled=False)
    result = await tb.execute("read_skill_file", {"path": "SKILL.md"})
    assert not result.ok and "文件过大" in result.payload["error"]


@pytest.mark.asyncio
async def test_run_script_builds_argv_and_creates_session_once():
    session = _FakeSession()
    opened = {"count": 0}

    class _CM:
        async def __aenter__(self_inner):
            opened["count"] += 1
            return session

        async def __aexit__(self_inner, *exc):
            return False

    tb = _toolbox(factory=lambda: _CM())

    first = await tb.execute("run_skill_script", {"path": "scripts/gen.py", "args": ["-v", "x"]})
    second = await tb.execute("run_skill_script", {"path": "scripts/gen.py"})

    assert first.ok and first.payload["exit_code"] == 0
    assert second.ok
    assert opened["count"] == 1, "沙箱会话必须复用一个，不能每次工具调用新建"
    assert session.calls[0]["command"] == ["python3", "/workspace/scripts/gen.py", "-v", "x"]
    assert session.calls[1]["command"] == ["python3", "/workspace/scripts/gen.py"]
    assert session.calls[0]["stdin"] is None

    await tb.aclose()


@pytest.mark.asyncio
async def test_run_script_with_stdin_uses_redirect():
    session = _FakeSession()
    cm = _FakeCM(session)
    tb = _toolbox(factory=lambda: cm)

    result = await tb.execute("run_skill_script", {"path": "scripts/gen.py", "stdin": "输入内容"})

    assert result.ok
    command = session.calls[0]["command"]
    assert command[0] == "sh" and ".enjiu_input" in command[2]
    assert session.calls[0]["stdin"] == "输入内容"
    await tb.aclose()


class _FakeCM:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_run_script_validates_args_and_path():
    tb = _toolbox(session=_FakeSession())
    too_many = await tb.execute(
        "run_skill_script", {"path": "scripts/gen.py", "args": [str(i) for i in range(40)]}
    )
    assert not too_many.ok and "参数过多" in too_many.payload["error"]

    not_list = await tb.execute("run_skill_script", {"path": "scripts/gen.py", "args": "python3 x.py"})
    assert not not_list.ok and "必须是字符串数组" in not_list.payload["error"]

    outside = await tb.execute("run_skill_script", {"path": "../evil.py"})
    assert not outside.ok and "非法" in outside.payload["error"]

    unsupported = await tb.execute("run_skill_script", {"path": "assets/logo.png"})
    assert not unsupported.ok


@pytest.mark.asyncio
async def test_run_script_rejected_when_scripts_disabled():
    tb = _toolbox(scripts_enabled=False)
    result = await tb.execute("run_skill_script", {"path": "scripts/gen.py"})
    assert not result.ok and "脚本开关未开启" in result.payload["error"]


# ── 接线：协议闸门与节点结果 ─────────────────────────────────────────────


def test_compat_cfg_rewrites_native_and_rejects_others():
    native = LlmConfig("qwen", "qwen-plus", "https://dashscope.aliyuncs.com/api/v1", "k")
    assert agent_runner._compat_cfg(native).api_base.endswith("/compatible-mode/v1")

    zhipu = LlmConfig("zhipu", "glm-4", "https://open.bigmodel.cn/api/paas/v4", "k")
    with pytest.raises(ClassifiedError) as exc_info:
        agent_runner._compat_cfg(zhipu)
    assert exc_info.value.code == ErrorCode.SKILL_AGENT_UNSUPPORTED_PROTOCOL

    compat = LlmConfig("custom", "m", "https://gw.example.com/v1", "k")
    assert agent_runner._compat_cfg(compat) is compat


@pytest.mark.asyncio
async def test_runner_assembles_outputs_and_metadata(monkeypatch):
    ctx, _ = _ctx({"timeout": 120, "max_steps": 4})

    monkeypatch.setattr(agent_runner, "_resolve_cfg", lambda *a, **k: _CFG)

    async def fake_run_agent(**kwargs):
        assert "SKILL.md" in kwargs["system_prompt"]
        assert "scripts/gen.py" in kwargs["system_prompt"]
        steps = [agent_loop.AgentStep(tool="run_skill_script", arguments={"path": "scripts/gen.py"})]
        return agent_loop.AgentOutcome(
            text="答案", steps=steps, usage=TokenUsage(11, 7), turns=2,
            finish_reason="stop", sandbox_id="sb-9",
        )

    monkeypatch.setattr(agent_runner, "run_agent", fake_run_agent)

    result = await agent_runner.run_skill_agent(
        ctx,
        skill_id=32,
        skill_name="周报生成",
        files=dict(_FILES),
        body="# 说明",
        script_count=1,
        scripts_enabled=True,
        input_text="写周报",
    )

    assert result.outputs["text"] == "答案"
    assert result.outputs["source"] == "skill"
    assert result.outputs["structured"]["tool_calls"] == 1
    assert result.outputs["structured"]["sandbox_id"] == "sb-9"
    assert result.metadata["inputs"]["execution_mode"] == "agent"
    assert result.metadata["turns"] == 2
    assert result.usage is not None and result.usage.total_tokens == 18


@pytest.mark.asyncio
async def test_executor_dispatches_agent_mode(monkeypatch):
    """tool_call 节点的 agent 分支：读包 → 读 SKILL.md → 交给 Agent，不碰另两条分支。"""
    from types import SimpleNamespace

    from app.core.workflow_engine.executors.tool_call import ToolCallExecutor
    from app.models.skill_pack import SKILL_STATUS_ENABLED

    pack = SimpleNamespace(
        id=32, tenant_id=1, name="weekly", display_name="周报生成",
        status=SKILL_STATUS_ENABLED, script_count=1, scripts_enabled=True,
        storage_prefix="tenants/1/skill_packs/weekly",
    )

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, model, key):
            return pack

    import app.db.session as db_session

    monkeypatch.setattr(db_session, "SessionLocal", lambda: _DB())

    import app.services.skill_pack_service as pack_service

    monkeypatch.setattr(pack_service, "load_pack_files", lambda db, p: dict(_FILES))
    monkeypatch.setattr(
        "app.core.workflow_engine.executors.tool_call._load_skill_body",
        lambda tenant, name, prefix: "# 说明",
    )

    captured = {}

    async def fake_agent(ctx, **kwargs):
        captured.update(kwargs)
        from app.core.workflow_engine.executors.base import NodeExecutionResult

        return NodeExecutionResult(outputs={"text": "ok"})

    monkeypatch.setattr(
        "app.core.workflow_engine.executors.skill_agent.run_skill_agent", fake_agent
    )

    ctx, _ = _ctx({
        "source": "skill", "skill_id": 32, "execution_mode": "agent",
        "input": "写周报", "model": "qwen-plus", "provider": "qwen",
        "api_base": "https://x/v1", "api_key": "k",
    })
    result = await ToolCallExecutor().execute(ctx)

    assert result.outputs["text"] == "ok"
    assert captured["skill_name"] == "周报生成"
    assert "SKILL.md" in captured["files"]
    assert captured["body"] == "# 说明"
    assert captured["input_text"] == "写周报"


@pytest.mark.asyncio
async def test_executor_rejects_agent_when_scripts_disabled(monkeypatch):
    from types import SimpleNamespace

    from app.core.workflow_engine.executors.tool_call import ToolCallExecutor
    from app.models.skill_pack import SKILL_STATUS_ENABLED

    pack = SimpleNamespace(
        id=32, tenant_id=1, name="weekly", display_name="周报生成",
        status=SKILL_STATUS_ENABLED, script_count=2, scripts_enabled=False,
        storage_prefix="tenants/1/skill_packs/weekly",
    )

    class _DB:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, model, key):
            return pack

    import app.db.session as db_session

    monkeypatch.setattr(db_session, "SessionLocal", lambda: _DB())

    ctx, _ = _ctx({
        "source": "skill", "skill_id": 32, "execution_mode": "agent", "input": "x",
    })
    with pytest.raises(ClassifiedError) as exc_info:
        await ToolCallExecutor().execute(ctx)
    assert exc_info.value.code == ErrorCode.SKILL_SCRIPT_DISABLED
