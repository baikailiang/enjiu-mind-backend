"""
v1 API 聚合路由。

按进程角色拆成两组：
- `admin_router`：管理面（编辑、发布、权限、知识库、模型…）
- `runtime_router`：运行面（对外可访问的 OAuth 回跳等）

`APP_ROLE=all` 时两组都挂（等价于改造前的单进程），`admin` / `runtime` 只挂其中一组。
两组的路径都不变 —— 分流靠部署层的网关，不靠改 URL。
"""
from fastapi import APIRouter

from app.api.v1.endpoints import (
    auth, desktop_auth, users, knowledge, knowledge_topics, capture, models,
    chat, org, kgraph, global_kgraph, mcp, skill_packs, agent_tools, agent_chat,
    agent_tasks, agent_task_admin, agent_task_tools, memories,
    agent_definitions, plugins, security, desktop_plaza, desktop_media, desktop_dictation,
    expert_market, skill_market, connector_market, collab, library_team,
    connectors, experts, skills_admin,
)

# ============================================================
# 管理面
# ============================================================
admin_router = APIRouter()
admin_router.include_router(auth.router)
admin_router.include_router(desktop_auth.router)
admin_router.include_router(users.router)
admin_router.include_router(knowledge.router)
admin_router.include_router(knowledge_topics.router)
admin_router.include_router(capture.router)
admin_router.include_router(models.router)
admin_router.include_router(kgraph.router)
admin_router.include_router(global_kgraph.router)
admin_router.include_router(chat.router)
# 文档智能体问答：与普通 RAG 共用 /chat 前缀，路径带 /documents/{task_id}/agent
admin_router.include_router(agent_chat.router)
# 平台级长期记忆：工作流、任务等来源统一管理
admin_router.include_router(memories.router)
# 通用智能体任务：输入目标 → task-agent 执行 → SSE 计划/工具/回答
admin_router.include_router(agent_tasks.router)
admin_router.include_router(collab.router)
admin_router.include_router(library_team.router)
admin_router.include_router(agent_definitions.router)
# 文档智能体工具网关：由 agent-engine 携带运行上下文回调，属于内部服务调用
admin_router.include_router(agent_tools.router)
# 通用任务智能体工具网关（kb_search）
admin_router.include_router(agent_task_tools.router)
# 任务治理：配额策略、用量与审计查询（租户管理员）
admin_router.include_router(agent_task_admin.router)
admin_router.include_router(org.router)
admin_router.include_router(mcp.router)
admin_router.include_router(skill_packs.router)
# 插件市场：目录全员可读，安装/卸载仅管理员（共用引擎收缩到平台超管）
admin_router.include_router(plugins.router)
admin_router.include_router(desktop_plaza.router)
admin_router.include_router(desktop_media.router)
# 桌面端语音输入：任务发送前的短录音听写，按音频解码、只返回纯文本
admin_router.include_router(desktop_dictation.router)
# 专家市场：全新独立域（不复用技能包/广场/智能体定义）；目录全员可读，发布/下架管理员
admin_router.include_router(expert_market.router)
# 技能市场：SKILL.md 技能包独立域（不复用业务技能包）；目录全员可读，发布管理员
admin_router.include_router(skill_market.router)
# 通用连接器市场：任意 MCP 连接器目录 + OAuth broker；目录全员可读，发布管理员
admin_router.include_router(connector_market.router)
# 学校自建只读连接器（与连接器市场无关）
admin_router.include_router(connectors.router)
# 学校自建专家（名称 / 说明 / 指令 / 引用技能与知识库 / 启停 / 角色开放）
admin_router.include_router(experts.router)
# 学校技能管理：导入 / 版本记录 / 启停 / 角色开放（本体复用 /skill-packs）
admin_router.include_router(skills_admin.router)
# 安全中心 P0：只读总览、引擎健康、智能体风险、待审批
admin_router.include_router(security.router)

# ============================================================
# 运行面（对外）
# ============================================================
runtime_router = APIRouter()
# 连接器 OAuth 回跳：无登录态，靠 state + PKCE 单次性保护
runtime_router.include_router(connector_market.callback_router)

# 兼容入口：既有代码（含测试）仍然按 api_router 引入，等价于全量挂载
api_router = APIRouter()
api_router.include_router(admin_router)
api_router.include_router(runtime_router)
