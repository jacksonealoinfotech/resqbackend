"""Video upload and owner-accessible video endpoints."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.common.validators import parse_object_id
from app.core.config import get_settings
from app.core.constants import DEFAULT_PAGE, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.exceptions import BadRequestError, ValidationError
from app.core.pagination import PaginatedResponse, PaginationParams
from app.core.responses import MessageResponse, SuccessResponse
from app.db.mongo import get_db
from app.modules.auth.dependencies import require_active_user, require_admin
from app.modules.users.models import UserDocument
from app.modules.videos.models import VideoDocument
from app.modules.videos.repository import VideoRepository
from app.modules.videos.schemas import VideoOwnerOption, VideoResponse
from app.modules.videos.service import VideoService

router = APIRouter(prefix="/videos", tags=["Videos"])
admin_router = APIRouter(prefix="/admin/videos", tags=["Admin · Videos"])


class VideoListFilters:
    def __init__(
        self,
        *,
        from_date: datetime | None,
        to_date: datetime | None,
        sort_order: Literal["newest", "oldest"],
        user_ids: list[ObjectId] | None = None,
    ) -> None:
        self.from_date = from_date
        self.to_date = to_date
        self.sort_order = sort_order
        self.user_ids = user_ids


def _normalize_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _date_range(
    period: Literal["today", "last_month"] | None,
    from_date: datetime | None,
    to_date: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    if period is not None and (from_date is not None or to_date is not None):
        raise BadRequestError("Use either period or fromDate/toDate filters, not both.")
    now = datetime.now(UTC)
    if period == "today":
        from_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
        to_date = now
    elif period == "last_month":
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        previous_month_end = month_start - timedelta(microseconds=1)
        from_date = previous_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        to_date = previous_month_end
    from_date = _normalize_datetime(from_date)
    to_date = _normalize_datetime(to_date)
    if from_date is not None and to_date is not None and from_date > to_date:
        raise BadRequestError("fromDate must be earlier than or equal to toDate.")
    return from_date, to_date


def _parse_user_ids(user_ids: list[str] | None) -> list[ObjectId] | None:
    parsed_user_ids: list[ObjectId] = []
    for raw_ids in user_ids or []:
        for raw_id in raw_ids.split(","):
            object_id = parse_object_id(raw_id.strip())
            if object_id is None:
                raise BadRequestError(f"Invalid user ID: {raw_id.strip()}.")
            if object_id not in parsed_user_ids:
                parsed_user_ids.append(object_id)
    return parsed_user_ids or None


def get_video_list_filters(
    period: Annotated[Literal["today", "last_month"] | None, Query()] = None,
    from_date: Annotated[datetime | None, Query(alias="fromDate")] = None,
    to_date: Annotated[datetime | None, Query(alias="toDate")] = None,
    sort: Annotated[Literal["newest", "oldest"], Query()] = "newest",
) -> VideoListFilters:
    """Resolve optional date presets or explicit date-time bounds."""
    from_date, to_date = _date_range(period, from_date, to_date)
    return VideoListFilters(
        from_date=from_date,
        to_date=to_date,
        sort_order=sort,
    )


def get_admin_video_list_filters(
    period: Annotated[Literal["today", "last_month"] | None, Query()] = None,
    from_date: Annotated[datetime | None, Query(alias="fromDate")] = None,
    to_date: Annotated[datetime | None, Query(alias="toDate")] = None,
    user_ids: Annotated[list[str] | None, Query(alias="userIds")] = None,
    sort: Annotated[Literal["newest", "oldest"], Query()] = "newest",
) -> VideoListFilters:
    from_date, to_date = _date_range(period, from_date, to_date)
    return VideoListFilters(
        from_date=from_date,
        to_date=to_date,
        sort_order=sort,
        user_ids=_parse_user_ids(user_ids),
    )


def get_video_service(
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
) -> VideoService:
    return VideoService(VideoRepository(db))


def get_pagination(
    page: Annotated[int, Query(ge=1)] = DEFAULT_PAGE,
    page_size: Annotated[int, Query(alias="pageSize", ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> PaginationParams:
    return PaginationParams(page=page, page_size=page_size)


@router.post(
    "/upload",
    response_model=SuccessResponse[VideoResponse],
    status_code=status.HTTP_201_CREATED,
)
async def upload_video(
    user: UserDocument = Depends(require_active_user),
    service: VideoService = Depends(get_video_service),
    file: UploadFile = File(...),
    description: str | None = Form(default=None, max_length=1000),
) -> SuccessResponse[VideoResponse]:
    video = await _save_video_upload(file, description, user, service)
    return SuccessResponse(data=VideoResponse.from_document(video), message="Video uploaded.")


async def _save_video_upload(
    file: UploadFile,
    description: str | None,
    user: UserDocument,
    service: VideoService,
) -> VideoDocument:
    content_type = (file.content_type or "").lower()
    if not content_type.startswith("video/"):
        raise ValidationError("Only video files are allowed.")
    max_bytes = get_settings().VIDEO_MAX_UPLOAD_BYTES
    content = await file.read(max_bytes + 1)
    if not content:
        raise BadRequestError("The uploaded video is empty.")
    if len(content) > max_bytes:
        raise BadRequestError(f"Video exceeds the {max_bytes}-byte upload limit.")
    return await service.create(
        user,
        filename=file.filename or "video",
        content_type=content_type,
        content=content,
        description=description,
    )


@admin_router.post(
    "/upload",
    response_model=SuccessResponse[VideoResponse],
    status_code=status.HTTP_201_CREATED,
)
async def admin_upload_video(
    admin: UserDocument = Depends(require_admin),
    service: VideoService = Depends(get_video_service),
    file: UploadFile = File(...),
    description: str | None = Form(default=None, max_length=1000),
) -> SuccessResponse[VideoResponse]:
    """Upload a video as an administrator for subsequent accident analysis."""
    video = await _save_video_upload(file, description, admin, service)
    return SuccessResponse(data=VideoResponse.from_document(video), message="Video uploaded.")


@router.get("/my-videos", response_model=SuccessResponse[PaginatedResponse[VideoResponse]])
async def list_my_videos(
    user: UserDocument = Depends(require_active_user),
    service: VideoService = Depends(get_video_service),
    pagination: PaginationParams = Depends(get_pagination),
    filters: VideoListFilters = Depends(get_video_list_filters),
) -> SuccessResponse[PaginatedResponse[VideoResponse]]:
    return SuccessResponse(
        data=await service.list_mine(
            user.id,
            pagination,
            from_date=filters.from_date,
            to_date=filters.to_date,
            sort_order=filters.sort_order,
        )
    )


@router.get("/{video_id}", response_model=SuccessResponse[VideoResponse])
async def get_my_video(
    video_id: str,
    user: UserDocument = Depends(require_active_user),
    service: VideoService = Depends(get_video_service),
) -> SuccessResponse[VideoResponse]:
    video = await service.get(video_id, user)
    return SuccessResponse(data=await service.to_response(video))


@router.delete("/{video_id}", response_model=MessageResponse)
async def delete_my_video(
    video_id: str,
    user: UserDocument = Depends(require_active_user),
    service: VideoService = Depends(get_video_service),
) -> MessageResponse:
    video = await service.get(video_id, user)
    await service.delete(video)
    return MessageResponse(message="Video deleted.")


@admin_router.get("", response_model=SuccessResponse[PaginatedResponse[VideoResponse]])
async def list_all_videos(
    _: UserDocument = Depends(require_admin),
    service: VideoService = Depends(get_video_service),
    pagination: PaginationParams = Depends(get_pagination),
    filters: VideoListFilters = Depends(get_admin_video_list_filters),
) -> SuccessResponse[PaginatedResponse[VideoResponse]]:
    return SuccessResponse(
        data=await service.list_all(
            pagination,
            owner_ids=filters.user_ids,
            from_date=filters.from_date,
            to_date=filters.to_date,
            sort_order=filters.sort_order,
        )
    )


@admin_router.get("/users", response_model=SuccessResponse[PaginatedResponse[VideoOwnerOption]])
async def list_video_owners(
    _: UserDocument = Depends(require_admin),
    service: VideoService = Depends(get_video_service),
    pagination: PaginationParams = Depends(get_pagination),
    search: Annotated[str | None, Query(max_length=100)] = None,
) -> SuccessResponse[PaginatedResponse[VideoOwnerOption]]:
    """List users with uploaded videos for the admin video owner selector."""
    owners = await service.list_video_owners(pagination, search)
    return SuccessResponse(data=owners)


@admin_router.get("/{video_id}", response_model=SuccessResponse[VideoResponse])
async def get_any_video(
    video_id: str,
    _: UserDocument = Depends(require_admin),
    service: VideoService = Depends(get_video_service),
) -> SuccessResponse[VideoResponse]:
    video = await service.get(video_id, _, admin=True)
    return SuccessResponse(data=await service.to_response(video))


@admin_router.delete("/{video_id}", response_model=MessageResponse)
async def delete_any_video(
    video_id: str,
    _: UserDocument = Depends(require_admin),
    service: VideoService = Depends(get_video_service),
) -> MessageResponse:
    video = await service.get(video_id, _, admin=True)
    await service.delete(video)
    return MessageResponse(message="Video deleted.")
