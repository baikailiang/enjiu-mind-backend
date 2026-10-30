"""
v1 API 聚合路由。
"""
from fastapi import APIRouter

from app.api.v1.endpoints import (
    auth, users, knowledge, models, workflows, workflow_inputs, workflow_copilot,
    workflow_apps, workflow_app_channels, workflow_app_dingtalk, workflow_app_public,
    workflow_app_assets, workflow_app_feishu, workflow_app_credentials,
    workflow_app_generic_channels,
    channel_webhooks,
    chat, org, kgraph, global_kgraph, mcp, skill_packs,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(knowledge.router)
api_router.include_router(models.router)
# 上传路由必须独立于 workflows.router（后者带 4MB 请求体闸门），且路径在 /workflows
# 之下，所以放在它前面。路径 /workflows/{id}/inputs 不会被 /workflows/{id} 吞掉。
api_router.include_router(workflow_inputs.router)
# Copilot 的 /workflows/copilot/... 也是静态段，必须排在 /workflows/{workflow_id} 之前
api_router.include_router(workflow_copilot.router)
# /apps 是独立前缀，放在 workflows 之外；应用只读固定发布版本，不暴露编辑器接口。
api_router.include_router(workflow_app_channels.router)
api_router.include_router(workflow_app_dingtalk.router)
api_router.include_router(workflow_app_feishu.router)
api_router.include_router(workflow_app_credentials.router)
# 通用渠道：管理配置（/apps 前缀，管理员）与平台回调（/channels 前缀，公开）。
# 回调不带登录依赖，靠平台验签 + 渠道 ID + 幂等键保护。
api_router.include_router(workflow_app_generic_channels.router)
api_router.include_router(channel_webhooks.router)
api_router.include_router(workflow_apps.router)
# 公开应用只认应用 token，不挂登录依赖；执行身份由应用配置决定。
api_router.include_router(workflow_app_public.router)
# 分享页品牌素材：公开只读，key 带随机串，无需登录。
api_router.include_router(workflow_app_assets.router)
api_router.include_router(workflows.router)
api_router.include_router(kgraph.router)
api_router.include_router(global_kgraph.router)
api_router.include_router(chat.router)
api_router.include_router(org.router)
api_router.include_router(mcp.router)
api_router.include_router(skill_packs.router)
