"""Notification endpoints for the signed-in account (`/api/v1/notifications`). Admins included."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.core.pagination import PaginatedResponse, PaginationParams
from app.core.responses import MessageResponse, SuccessResponse
from app.db.mongo import get_db
from app.modules.auth.dependencies import require_active_user
from app.modules.notifications.schemas import NotificationResponse, UnreadCountResponse
from app.modules.notifications.service import NotificationService
from app.modules.users.models import UserDocument
from app.modules.videos.router import get_pagination

router = APIRouter(prefix="/notifications", tags=["Notifications"])


def get_notification_service(
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
) -> NotificationService:
    return NotificationService(db)


Me = Annotated[UserDocument, Depends(require_active_user)]
Service = Annotated[NotificationService, Depends(get_notification_service)]


@router.get("", response_model=SuccessResponse[PaginatedResponse[NotificationResponse]])
async def list_notifications(
    user: Me,
    service: Service,
    pagination: PaginationParams = Depends(get_pagination),
    unread_only: Annotated[bool, Query(alias="unreadOnly")] = False,
) -> SuccessResponse[PaginatedResponse[NotificationResponse]]:
    """My notifications, newest first."""
    return SuccessResponse(
        data=await service.list_mine(user.id, pagination, unread_only=unread_only)
    )


@router.get("/unread-count", response_model=SuccessResponse[UnreadCountResponse])
async def unread_count(user: Me, service: Service) -> SuccessResponse[UnreadCountResponse]:
    """Badge count for the bell icon."""
    return SuccessResponse(data=UnreadCountResponse(unread=await service.unread_count(user.id)))


@router.patch("/read-all", response_model=SuccessResponse[UnreadCountResponse])
async def mark_all_read(user: Me, service: Service) -> SuccessResponse[UnreadCountResponse]:
    marked = await service.mark_all_read(user.id)
    return SuccessResponse(
        data=UnreadCountResponse(unread=0), message=f"{marked} notification(s) marked as read."
    )


@router.patch("/{notification_id}/read", response_model=SuccessResponse[NotificationResponse])
async def mark_read(
    notification_id: str, user: Me, service: Service
) -> SuccessResponse[NotificationResponse]:
    return SuccessResponse(data=await service.mark_read(user.id, notification_id))


@router.delete("/{notification_id}", response_model=MessageResponse)
async def delete_notification(notification_id: str, user: Me, service: Service) -> MessageResponse:
    await service.delete(user.id, notification_id)
    return MessageResponse(message="Notification deleted.")
