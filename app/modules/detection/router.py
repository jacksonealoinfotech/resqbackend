"""Accident detection endpoints for a user's own videos."""

from datetime import UTC, datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response, status
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.common.validators import parse_object_id
from app.core.exceptions import BadRequestError
from app.core.pagination import PaginatedResponse, PaginationParams
from app.core.responses import SuccessResponse
from app.db.mongo import get_db
from app.modules.auth.dependencies import require_active_user, require_admin
from app.modules.detection.models import DetectionStatus
from app.modules.detection.repository import DetectionRepository, DetectionSort
from app.modules.detection.schemas import (
    AccidentLocationsResponse,
    AccidentMapPoint,
    AdminDashboardResponse,
    DetectionDetailsResponse,
    DetectionResultResponse,
    DetectionStatsResponse,
    UserDashboardResponse,
)
from app.modules.detection.service import DetectionService
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository
from app.modules.videos.repository import VideoRepository
from app.modules.videos.router import get_pagination, get_video_service
from app.modules.videos.service import VideoService

router = APIRouter(prefix="/videos", tags=["Accident Detection"])
detections_router = APIRouter(prefix="/detections", tags=["Accident Detection"])
admin_router = APIRouter(prefix="/admin/detections", tags=["Admin · Accident Detection"])
admin_videos_router = APIRouter(prefix="/admin/videos", tags=["Admin · Video Accident Detection"])

MAX_MAP_POINTS = 1000


def get_detection_service(
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
) -> DetectionService:
    return DetectionService(DetectionRepository(db))


@router.post(
    "/{video_id}/detect",
    response_model=SuccessResponse[DetectionResultResponse],
    status_code=status.HTTP_202_ACCEPTED,
    responses={503: {"description": "Accident detection model is not installed"}},
)
async def detect_accidents(
    video_id: str,
    background_tasks: BackgroundTasks,
    response: Response,
    force: Annotated[bool, Query(description="Re-run even if a completed result exists")] = False,
    user: UserDocument = Depends(require_active_user),
    videos: VideoService = Depends(get_video_service),
    service: DetectionService = Depends(get_detection_service),
) -> SuccessResponse[DetectionResultResponse]:
    """Check one of the caller's videos for road accidents.

    - 202: a run was queued (status `pending`). Poll `GET /videos/{video_id}/results` until the
      status is `completed` or `failed`.
    - 200: nothing was started. The video already has a completed result (the stored record,
      returned as is; pass `force=true` to re-run) or a run is in progress.
    Failed runs can always be retried.
    """
    video = await videos.get(video_id, user)  # 404 if missing, 403 if not the caller's video
    detection, started = await service.start(video, user, force=force)
    if started:
        background_tasks.add_task(service.run, detection, video)
        message = "Accident detection started."
    else:
        response.status_code = status.HTTP_200_OK
        if detection.detection_status == DetectionStatus.COMPLETED:
            message = "This video was already checked; returning the saved result."
        else:
            message = "Accident detection is already in progress for this video."
    return SuccessResponse(data=DetectionResultResponse.from_document(detection), message=message)


@router.get("/{video_id}/results", response_model=SuccessResponse[DetectionResultResponse])
async def get_detection_results(
    video_id: str,
    user: UserDocument = Depends(require_active_user),
    videos: VideoService = Depends(get_video_service),
    service: DetectionService = Depends(get_detection_service),
) -> SuccessResponse[DetectionResultResponse]:
    """Latest accident detection result for one of the caller's videos (404 if never run)."""
    video = await videos.get(video_id, user)
    detection = await service.get_result(video)
    return SuccessResponse(data=DetectionResultResponse.from_document(detection))


@admin_videos_router.post(
    "/{video_id}/detect",
    response_model=SuccessResponse[DetectionResultResponse],
    status_code=status.HTTP_202_ACCEPTED,
    responses={503: {"description": "Accident detection model is not installed"}},
)
async def admin_detect_accidents(
    video_id: str,
    background_tasks: BackgroundTasks,
    response: Response,
    force: Annotated[bool, Query(description="Re-run even if a completed result exists")] = False,
    admin: UserDocument = Depends(require_admin),
    videos: VideoService = Depends(get_video_service),
    service: DetectionService = Depends(get_detection_service),
) -> SuccessResponse[DetectionResultResponse]:
    """Queue accident analysis for any video as an administrator."""
    video = await videos.get(video_id, admin, admin=True)
    detection, started = await service.start(video, admin, force=force)
    if started:
        background_tasks.add_task(service.run, detection, video)
        message = "Accident detection started."
    else:
        response.status_code = status.HTTP_200_OK
        if detection.detection_status == DetectionStatus.COMPLETED:
            message = "This video was already checked; returning the saved result."
        else:
            message = "Accident detection is already in progress for this video."
    return SuccessResponse(data=DetectionResultResponse.from_document(detection), message=message)


@admin_videos_router.get(
    "/{video_id}/results", response_model=SuccessResponse[DetectionResultResponse]
)
async def admin_get_detection_results(
    video_id: str,
    admin: UserDocument = Depends(require_admin),
    videos: VideoService = Depends(get_video_service),
    service: DetectionService = Depends(get_detection_service),
) -> SuccessResponse[DetectionResultResponse]:
    """Read the latest accident analysis result for any video as an administrator."""
    video = await videos.get(video_id, admin, admin=True)
    detection = await service.get_result(video)
    return SuccessResponse(data=DetectionResultResponse.from_document(detection))


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _object_id(raw: str | None, label: str) -> ObjectId | None:
    if raw is None:
        return None
    parsed = parse_object_id(raw.strip())
    if parsed is None:
        raise BadRequestError(f"Invalid {label}: {raw}.")
    return parsed


def get_admin_detection_filters(
    detection_status: Annotated[DetectionStatus | None, Query(alias="status")] = None,
    accident_detected: Annotated[bool | None, Query(alias="accidentDetected")] = None,
    user_id: Annotated[str | None, Query(alias="userId")] = None,
    video_id: Annotated[str | None, Query(alias="videoId")] = None,
    from_date: Annotated[datetime | None, Query(alias="fromDate")] = None,
    to_date: Annotated[datetime | None, Query(alias="toDate")] = None,
) -> MongoDocument:
    """Shared admin filters. Dates bound the detection's creation time."""
    from_date, to_date = _utc(from_date), _utc(to_date)
    if from_date and to_date and from_date > to_date:
        raise BadRequestError("fromDate must be earlier than or equal to toDate.")
    return DetectionRepository.build_filters(
        status=detection_status,
        accident_detected=accident_detected,
        user_id=_object_id(user_id, "user ID"),
        video_id=_object_id(video_id, "video ID"),
        from_date=from_date,
        to_date=to_date,
    )


def get_my_detection_filters(
    detection_status: Annotated[DetectionStatus | None, Query(alias="status")] = None,
    accident_detected: Annotated[bool | None, Query(alias="accidentDetected")] = None,
    video_id: Annotated[str | None, Query(alias="videoId")] = None,
    from_date: Annotated[datetime | None, Query(alias="fromDate")] = None,
    to_date: Annotated[datetime | None, Query(alias="toDate")] = None,
) -> MongoDocument:
    """Same filters as the admin list, without userId (the caller is always the owner)."""
    return get_admin_detection_filters(
        detection_status=detection_status,
        accident_detected=accident_detected,
        user_id=None,
        video_id=video_id,
        from_date=from_date,
        to_date=to_date,
    )


@detections_router.get(
    "", response_model=SuccessResponse[PaginatedResponse[DetectionDetailsResponse]]
)
async def list_my_detections(
    user: UserDocument = Depends(require_active_user),
    service: DetectionService = Depends(get_detection_service),
    pagination: PaginationParams = Depends(get_pagination),
    filters: MongoDocument = Depends(get_my_detection_filters),
    sort: Annotated[Literal["newest", "oldest"], Query()] = "newest",
) -> SuccessResponse[PaginatedResponse[DetectionDetailsResponse]]:
    """The caller's detection results (all statuses unless filtered), with video details."""
    filters["user_id"] = user.id
    return SuccessResponse(
        data=await service.list_with_details(filters, pagination, newest_first=sort == "newest")
    )


def _valid_timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise BadRequestError(f"Unknown time zone: {value}.") from None
    return value


@detections_router.get("/dashboard", response_model=SuccessResponse[UserDashboardResponse])
async def my_dashboard(
    user: UserDocument = Depends(require_active_user),
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
    service: DetectionService = Depends(get_detection_service),
    recent_limit: Annotated[int, Query(alias="recentLimit", ge=1, le=20)] = 5,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    timezone: Annotated[str, Query(alias="tz", max_length=64)] = "Asia/Kolkata",
) -> SuccessResponse[UserDashboardResponse]:
    """The caller's accident-detection dashboard in one call.

    Summary counts, the latest completed results and latest accidents in full detail, checks in
    progress, accident locations for a map, and checks/accidents per day for the last `days` days
    (calendar days in time zone `tz`, an IANA name such as Asia/Kolkata).
    """
    return SuccessResponse(
        data=await service.user_dashboard(
            user.id,
            VideoRepository(db),
            recent_limit=recent_limit,
            days=days,
            timezone=_valid_timezone(timezone),
        )
    )


@detections_router.get("/map", response_model=SuccessResponse[AccidentLocationsResponse])
async def accident_locations(
    user: UserDocument = Depends(require_active_user),
    service: DetectionService = Depends(get_detection_service),
    mine: Annotated[bool, Query(description="Only the caller's own accidents")] = False,
    from_date: Annotated[datetime | None, Query(alias="fromDate")] = None,
    to_date: Annotated[datetime | None, Query(alias="toDate")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_MAP_POINTS)] = MAX_MAP_POINTS,
) -> SuccessResponse[AccidentLocationsResponse]:
    """Latitude/longitude of every detected accident, newest first, for the user map.

    Includes all users' accidents (anonymous: no uploader or video details) unless `mine=true`.
    The caller's own markers have `isMine: true` and their `videoId`.
    """
    filters = get_my_detection_filters(
        detection_status=None,
        accident_detected=None,
        video_id=None,
        from_date=from_date,
        to_date=to_date,
    )
    if mine:
        filters["user_id"] = user.id
    return SuccessResponse(data=await service.accident_locations(user.id, filters, limit=limit))


@detections_router.get(
    "/ongoing", response_model=SuccessResponse[PaginatedResponse[DetectionDetailsResponse]]
)
async def list_my_ongoing_detections(
    user: UserDocument = Depends(require_active_user),
    service: DetectionService = Depends(get_detection_service),
    pagination: PaginationParams = Depends(get_pagination),
) -> SuccessResponse[PaginatedResponse[DetectionDetailsResponse]]:
    """The caller's detections that are still pending or processing, oldest first."""
    return SuccessResponse(data=await service.list_ongoing(pagination, user_id=user.id))


# ---------------------------------------------------------------------- admin dashboard


@admin_router.get("", response_model=SuccessResponse[PaginatedResponse[DetectionDetailsResponse]])
async def list_detections(
    _: UserDocument = Depends(require_admin),
    service: DetectionService = Depends(get_detection_service),
    pagination: PaginationParams = Depends(get_pagination),
    filters: MongoDocument = Depends(get_admin_detection_filters),
    sort: Annotated[
        DetectionSort,
        Query(description="newest | oldest | confidence (highest first)"),
    ] = "newest",
    search: Annotated[
        str | None,
        Query(
            max_length=100,
            description="Video filename, uploader name/email/phone, or a detection/video/user id",
        ),
    ] = None,
) -> SuccessResponse[PaginatedResponse[DetectionDetailsResponse]]:
    """All detection results for the admin list screen (filterable, searchable, paginated).

    Each item has the full result (status, confidence, accident timestamps, location, model
    parameters, processed video), the `video` (filename, url, type, size, description), the
    uploader `user` (name, email, phone, role, account status), derived `accidentCount`,
    `firstAccidentSeconds` and `processingSeconds`, and `alerts` (notifications sent / read).
    Use `GET /admin/detections/stats` with the same filters for the header counts.
    """
    return SuccessResponse(
        data=await service.admin_list(filters, pagination, sort=sort, search=search)
    )


@admin_router.get("/dashboard", response_model=SuccessResponse[AdminDashboardResponse])
async def admin_dashboard(
    _: UserDocument = Depends(require_admin),
    db: AsyncDatabase[MongoDocument] = Depends(get_db),
    service: DetectionService = Depends(get_detection_service),
    recent_limit: Annotated[int, Query(alias="recentLimit", ge=1, le=20)] = 5,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    timezone: Annotated[str, Query(alias="tz", max_length=64)] = "Asia/Kolkata",
    pagination: PaginationParams = Depends(get_pagination),
    filters: MongoDocument = Depends(get_admin_detection_filters),
    sort: Annotated[
        DetectionSort,
        Query(description="Detection list order: newest | oldest | confidence"),
    ] = "newest",
    search: Annotated[
        str | None,
        Query(
            max_length=100,
            description="Detection list search: filename, uploader name/email/phone, or an id",
        ),
    ] = None,
) -> SuccessResponse[AdminDashboardResponse]:
    """System-wide accident-detection overview for the admin dashboard in one call.

    Summary counts, AI model status, latest accidents / completed / failed checks in full detail,
    checks in progress, users with the most accidents, accident locations, per-day activity
    for the last `days` days (calendar days in time zone `tz`), and `detections`: one page of the
    full detection list. `page`, `pageSize`, `status`, `accidentDetected`, `userId`, `videoId`,
    `fromDate`, `toDate`, `search` and `sort` apply only to that list, exactly as on
    `GET /admin/detections`; the rest of the dashboard is always system-wide.
    """
    return SuccessResponse(
        data=await service.admin_dashboard(
            VideoRepository(db),
            UserRepository(db),
            recent_limit=recent_limit,
            days=days,
            timezone=_valid_timezone(timezone),
            list_filters=filters,
            list_pagination=pagination,
            list_sort=sort,
            list_search=search,
        )
    )


@admin_router.get("/stats", response_model=SuccessResponse[DetectionStatsResponse])
async def detection_stats(
    _: UserDocument = Depends(require_admin),
    service: DetectionService = Depends(get_detection_service),
    filters: MongoDocument = Depends(get_admin_detection_filters),
) -> SuccessResponse[DetectionStatsResponse]:
    """Counts by status and outcome for dashboard tiles (same filters as the list)."""
    return SuccessResponse(data=await service.admin_stats(filters))


@admin_router.get("/map", response_model=SuccessResponse[list[AccidentMapPoint]])
async def accident_map(
    _: UserDocument = Depends(require_admin),
    service: DetectionService = Depends(get_detection_service),
    filters: MongoDocument = Depends(get_admin_detection_filters),
    limit: Annotated[int, Query(ge=1, le=MAX_MAP_POINTS)] = 500,
) -> SuccessResponse[list[AccidentMapPoint]]:
    """Detected accidents with coordinates, newest first, for map markers."""
    return SuccessResponse(data=await service.admin_map(filters, limit=limit))


@admin_router.get(
    "/ongoing", response_model=SuccessResponse[PaginatedResponse[DetectionDetailsResponse]]
)
async def list_ongoing_detections(
    _: UserDocument = Depends(require_admin),
    service: DetectionService = Depends(get_detection_service),
    pagination: PaginationParams = Depends(get_pagination),
    user_id: Annotated[str | None, Query(alias="userId")] = None,
) -> SuccessResponse[PaginatedResponse[DetectionDetailsResponse]]:
    """All users' detections that are still pending or processing, oldest first."""
    return SuccessResponse(
        data=await service.list_ongoing(pagination, user_id=_object_id(user_id, "user ID"))
    )


@admin_router.get("/{detection_id}", response_model=SuccessResponse[DetectionDetailsResponse])
async def get_detection(
    detection_id: str,
    _: UserDocument = Depends(require_admin),
    service: DetectionService = Depends(get_detection_service),
) -> SuccessResponse[DetectionDetailsResponse]:
    """Full detail of one detection result."""
    return SuccessResponse(data=await service.admin_get(detection_id))
