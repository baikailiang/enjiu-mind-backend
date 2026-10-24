"""技能包 Agent 执行（模型自主读文件 / 跑脚本）。

入口：`tool_call` 节点 `source="skill"` 且 `execution_mode="agent"`。
"""
from .runner import run_skill_agent

__all__ = ["run_skill_agent"]
