"""技能包节点的执行模型解析：节点没选模型时应回落到租户默认模型（DEF-01）。

用户视角是「选一个技能 + 填输入」，模型属于平台能力而不是业务参数。

修复前：provider 为空被归一成 `"custom"`，模型中心按「用途 + 厂商 + 模型名」三元
精确匹配，`vendor='custom' AND model_name=''` 永远查不到任何记录；再回落到环境变量
`VLM_CUSTOM_MODEL`（model_type 是 llm 却用了视觉模型前缀，该变量也从未出现在 .env
里）→ 必然 LLM_CONFIG_ERROR。租户 1 明明登记了默认模型（deepseek-flash）却用不上，
所有「能力调用 → 技能包」只要没在节点上重复选一次模型就 100% 失败。

修复后钉住两件事：
1. 节点没选模型 → 取本租户（其次平台级）该用途下的默认模型，provider 与 model
   成对取自同一条记录，不允许拼出「厂商取默认、模型名取另一家」的错配组合；
2. 一条默认记录都没有时，文案必须指向「节点选模型 / 模型中心设默认」，不能再让
   用户去配一个不存在且前缀不对的环境变量。
"""
from types import SimpleNamespace

import pytest

from app.core.workflow_engine.errors import ClassifiedError, ErrorCode
from app.core.workflow_engine.executors import ToolCallExecutor
from app.models.skill_pack import SKILL_STATUS_ENABLED
from tests.workflow.test_executors import build_ctx, build_node


class _FakeSession:
    def __init__(self, objects):
        self._objects = objects

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, model, ident):
        return self._objects.get((getattr(model, "__name__", ""), ident))


def _pack():
    return SimpleNamespace(
        id=32,
        tenant_id=1,
        name="course-outline",
        display_name="课程大纲生成",
        status=SKILL_STATUS_ENABLED,
        script_count=0,
        scripts_enabled=False,
        storage_prefix=None,
    )


def _patch(monkeypatch, *, default_model):
    """把 DB、对象存储、模型调用都替换掉，只保留真实的模型配置解析逻辑。"""
    import app.db.session as db_session
    from app.core.workflow_engine.executors import llm as llm_mod
    from app.core.workflow_engine.executors import tool_call as tc_mod
    from app.core.workflow_engine.executors.base import TokenUsage
    from app.services import ai_model_service

    monkeypatch.setattr(
        db_session,
        "SessionLocal",
        lambda: _FakeSession({("SkillPack", 32): _pack()}),
    )
    monkeypatch.setattr(tc_mod, "_load_skill_body", lambda *args, **kwargs: "技能正文")
    seen = {"lookups": []}

    def fake_get_default_model(db, model_type, *, tenant_id=None):
        seen["lookups"].append((model_type, tenant_id))
        return default_model

    monkeypatch.setattr(ai_model_service, "get_default_model", fake_get_default_model)

    captured = {}

    async def fake_chat(cfg, messages, **kwargs):
        captured["cfg"] = cfg
        return "技能执行结果", TokenUsage(prompt_tokens=1, completion_tokens=1), "stop"

    monkeypatch.setattr(llm_mod, "chat_completion", fake_chat)
    return captured, seen


def _ctx(data):
    ctx = build_ctx(build_node("t", "tool_call", data))
    ctx.tenant_id = 1
    return ctx


@pytest.mark.asyncio
async def test_skill_without_model_uses_tenant_default(monkeypatch):
    """只选技能、不填模型 → 用租户默认模型跑通，而不是报配置错误。"""
    default = SimpleNamespace(
        id=13,
        tenant_id=1,
        model_type="llm",
        vendor="deepseek",
        model_name="deepseek-flash",
        api_base="https://api.deepseek.com/v1",
        api_key="sk-test",
    )
    captured, seen = _patch(monkeypatch, default_model=default)

    result = await ToolCallExecutor().execute(
        _ctx({"source": "skill", "skill_id": 32, "input": "生成一门 Python 入门课"})
    )

    assert result.outputs["text"] == "技能执行结果"
    assert seen["lookups"] == [("llm", 1)]
    # provider 与 model 必须成对来自同一条默认记录
    assert captured["cfg"].provider == "deepseek"
    assert captured["cfg"].model == "deepseek-flash"
    assert captured["cfg"].api_key == "sk-test"


@pytest.mark.asyncio
async def test_skill_explicit_model_wins_over_default(monkeypatch):
    """节点上显式选了模型时，不去读默认模型（保持原有优先级）。"""
    default = SimpleNamespace(
        id=13,
        tenant_id=1,
        model_type="llm",
        vendor="deepseek",
        model_name="deepseek-flash",
        api_base="https://api.deepseek.com/v1",
        api_key="sk-test",
    )
    captured, seen = _patch(monkeypatch, default_model=default)

    await ToolCallExecutor().execute(
        _ctx(
            {
                "source": "skill",
                "skill_id": 32,
                "input": "x",
                "provider": "qwen",
                "model": "qwen3.8-max",
                "api_base": "https://dashscope.example/v1",
                "api_key": "sk-node",
            }
        )
    )

    assert seen["lookups"] == []
    assert captured["cfg"].provider == "qwen"
    assert captured["cfg"].model == "qwen3.8-max"


@pytest.mark.asyncio
async def test_skill_without_any_default_model_reports_actionable_error(monkeypatch):
    """连默认模型都没有时，文案要指向「节点选模型 / 模型中心设默认」。"""
    _patch(monkeypatch, default_model=None)

    with pytest.raises(ClassifiedError) as exc_info:
        await ToolCallExecutor().execute(
            _ctx({"source": "skill", "skill_id": 32, "input": "x"})
        )

    exc = exc_info.value
    assert exc.code == ErrorCode.LLM_CONFIG_ERROR
    message = str(exc)
    assert "VLM_" not in message, "llm 用途不该指向视觉模型的环境变量前缀"
    assert "模型中心" in message
    assert "模型中心" in (exc.suggestion or "")
