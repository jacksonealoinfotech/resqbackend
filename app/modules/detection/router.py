"""Accident detection endpoints for a user's own videos."""

from fastapi import APIRouter, BackgroundTasks, Depends, Response, status
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.core.responses import SuccessResponse
from app.db.mongo import get_db
from app.modules.auth.dependencies import require_active_user
from app.modules.detection.repository import DetectionRepository
from app.modules.detection.schemas import DetectionResultResponse
from app.modules.detection.service import DetectionService
from app.modules.users.models import UserDocument
from app.modules.videos.router import get_video_service
from app.modules.videos.service import VideoService

router = APIRouter(prefix="/videos", tags=["Accident Detection"])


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
    user: UserDocument = Depends(require_active_user),
    videos: VideoService = Depends(get_video_service),
    service: DetectionService = Depends(get_detection_service),
) -> SuccessResponse[DetectionResultResponse]:
    """Queue AI accident detection for one of the caller's videos.

    Returns 202 immediately with status `pending`; poll `GET /videos/{video_id}/results` until the
    status is `completed` or `failed`. If a run is already in progress it is returned unchanged.
    """
    video = await videos.get(video_id, user)  # 404 if missing, 403 if not the caller's video
    detection, started = await service.start(video, user)
    if started:
        background_tasks.add_task(service.run, detection, video)
        message = "Accident detection started."
    else:
        response.status_code = status.HTTP_200_OK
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
