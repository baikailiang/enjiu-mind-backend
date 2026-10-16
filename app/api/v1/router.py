"""
v1 API 聚合路由。
"""
from fastapi import APIRouter

from app.api.v1.endpoints import (
    auth, users, knowledge, models, workflows, chat, org, kgraph, global_kgraph, mcp, skill_packs,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(knowledge.router)
api_router.include_router(models.router)
api_router.include_router(workflows.router)
api_router.include_router(kgraph.router)
api_router.include_router(global_kgraph.router)
api_router.include_router(chat.router)
api_router.include_router(org.router)
api_router.include_router(mcp.router)
api_router.include_router(skill_packs.router)
