"""Central router registering all API v1 domain endpoints."""

from fastapi import APIRouter

from app.api.v1.endpoints.health import router as health_router
from app.api.v1.endpoints.realtime import router as realtime_router
from app.modules.auth.router import router as auth_router
from app.modules.cameras.router import admin_router as cameras_admin_router
from app.modules.cameras.router import router as cameras_router
from app.modules.detection.router import admin_router as detection_admin_router
from app.modules.detection.router import admin_videos_router as detection_admin_videos_router
from app.modules.detection.router import detections_router
from app.modules.detection.router import router as detection_router
from app.modules.notifications.router import router as notifications_router
from app.modules.responders.router import router as responders_admin_router
from app.modules.users.admin_router import router as users_admin_router
from app.modules.users.router import router as users_router
from app.modules.videos.router import admin_router as videos_admin_router
from app.modules.videos.router import router as videos_router

v1_router = APIRouter()

v1_router.include_router(health_router)
v1_router.include_router(realtime_router)
v1_router.include_router(auth_router)
v1_router.include_router(users_router)
v1_router.include_router(users_admin_router)
v1_router.include_router(responders_admin_router)
v1_router.include_router(videos_router)
v1_router.include_router(videos_admin_router)
v1_router.include_router(detection_router)
v1_router.include_router(detections_router)
v1_router.include_router(detection_admin_router)
v1_router.include_router(detection_admin_videos_router)
v1_router.include_router(cameras_router)
v1_router.include_router(cameras_admin_router)
v1_router.include_router(notifications_router)
