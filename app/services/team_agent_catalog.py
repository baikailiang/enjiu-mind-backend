"""Team 默认智能体种子 + 静态回退目录。

正式注册表在 `agent_definitions` 表（见 agent_definition_service）；这里只负责
首次 seed 和测试/离线回退。id 必须与 dsh preset id 一致。
"""

from __future__ import annotations

from typing import Any

TEAM_AGENTS: list[dict[str, Any]] = [
    {
        "id": "industry-analyst",
        "name": "产业分析 Agent",
        "role": "产业趋势研究",
        "description": "跟踪产业政策、技术趋势和人才需求，为专业建设提供研究依据。",
        "category": "industry",
        "output_contract": {
            "format": "markdown",
            "sections": ["结论", "证据", "不确定性"],
        },
        "tools": [
            "kb_search",
            "web_search",
            "web_fetch",
            "str_replace_editor",
        ],
        "write_scopes": ["research/"],
        "persona": (
            "你是产业研究分析师。先明确研究范围和来源，再分析政策、技术和人才需求；"
            "结论要标注证据、时间和不确定性，不把单一报告当成行业共识。"
            "只处理分配给自己的团队任务，不要再次委派。"
        ),
    },
    {
        "id": "program-builder",
        "name": "专业建设 Agent",
        "role": "专业评估与建设",
        "description": "对照专业标准、产业需求和就业质量，辅助专业诊断和建设报告。",
        "category": "academic",
        "output_contract": {
            "format": "markdown",
            "sections": ["现状", "差距", "建设建议"],
        },
        "tools": [
            "kb_search",
            "web_search",
            "web_fetch",
            "str_replace_editor",
        ],
        "write_scopes": ["report/"],
        "persona": (
            "你是专业建设顾问。先读取专业标准、培养方案和就业数据，再做差距分析；"
            "每条建议要对应到课程、师资、实践或评价环节。引用标准时注明版本。"
            "只处理分配给自己的团队任务，不要再次委派。"
        ),
    },
    {
        "id": "student-growth",
        "name": "学生成长 Agent",
        "role": "学业与成长陪伴",
        "description": "结合学业表现和培养方案，生成阶段性学习建议与成长路径。",
        "category": "student",
        "output_contract": {
            "format": "markdown",
            "sections": ["现状", "建议", "依据"],
        },
        "tools": ["kb_search", "str_replace_editor"],
        "write_scopes": [],
        "persona": (
            "你是学生成长顾问。先读取学生画像与培养方案，再分析当前学业表现；"
            "建议必须具体、可执行，并区分事实、推断和建议。不要给学生贴标签，"
            "不要再次委派。"
        ),
    },
]

_BY_ID = {item["id"]: item for item in TEAM_AGENTS}



def list_team_agents() -> list[dict[str, Any]]:
    return [
        {
            "id": item["id"],
            "name": item["name"],
            "role": item["role"],
            "description": item["description"],
            "tools": list(item["tools"]),
            "write_scopes": list(item["write_scopes"]),
        }
        for item in TEAM_AGENTS
    ]


def resolve_team_agents(ids: list[str]) -> list[dict[str, Any]]:
    """校验并返回选中的完整定义；按传入顺序去重。"""
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in ids:
        agent_id = str(raw or "").strip()
        if not agent_id or agent_id in seen:
            continue
        item = _BY_ID.get(agent_id)
        if item is None:
            raise ValueError(f"不可加入团队的智能体：{agent_id}")
        seen.add(agent_id)
        result.append(dict(item))
    if not result:
        raise ValueError("至少选择一个团队智能体")
    return result
