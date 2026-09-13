"""
v1 API 聚合路由。
"""
from fastapi import APIRouter

from app.api.v1.endpoints import auth, users, knowledge, models, workflows

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(knowledge.router)
api_router.include_router(models.router)
api_router.include_router(workflows.router)
