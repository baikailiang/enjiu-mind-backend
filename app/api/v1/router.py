"""
v1 API 聚合路由（学校管理端精简版）。

保留学校管理端、资料库基础管理、专家/技能/连接器市场与桌面接入能力；
已移除 RAG 问答、智能体任务、长期记忆、知识图谱与沙箱相关接口。
"""
from fastapi import APIRouter

from app.api.v1.endpoints import (
    auth, desktop_auth, users, knowledge, capture, models,
    org, skill_packs, desktop_plaza, desktop_media, desktop_dictation,
    expert_market, skill_market, connector_market, library_team,
    connectors, experts, skills_admin, school_market, school_library, library_org,
    school_audit,
)

admin_router = APIRouter()
admin_router.include_router(auth.router)
admin_router.include_router(desktop_auth.router)
admin_router.include_router(users.router)
admin_router.include_router(knowledge.router)
admin_router.include_router(capture.router)
admin_router.include_router(models.router)
admin_router.include_router(org.router)
admin_router.include_router(skill_packs.router)
admin_router.include_router(desktop_plaza.router)
admin_router.include_router(desktop_media.router)
admin_router.include_router(desktop_dictation.router)
admin_router.include_router(expert_market.router)
admin_router.include_router(skill_market.router)
admin_router.include_router(connector_market.router)
admin_router.include_router(connectors.router)
admin_router.include_router(experts.router)
admin_router.include_router(skills_admin.router)
admin_router.include_router(school_market.router)
admin_router.include_router(school_library.router)
admin_router.include_router(school_audit.router)
admin_router.include_router(library_org.router)
admin_router.include_router(library_team.router)

runtime_router = APIRouter()
runtime_router.include_router(connector_market.callback_router)

api_router = APIRouter()
api_router.include_router(admin_router)
api_router.include_router(runtime_router)
