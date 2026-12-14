"""Accident detection workflow: start a run, process it in the background, read results."""

import asyncio
import tempfile
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from bson import ObjectId

from app.common.enums import UserRole
from app.common.types import MongoDocument
from app.common.utils import utc_now
from app.common.validators import parse_object_id
from app.core.config import get_settings
from app.core.exceptions import ResourceNotFoundError
from app.core.logging import get_logger
from app.core.pagination import PaginatedResponse, PaginationParams
from app.infrastructure.http.client import get_http_client
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.infrastructure.storage.adapter import StorageAdapter, get_storage_adapter
from app.modules.detection.model import AccidentModel, get_accident_model, model_status
from app.modules.detection.models import (
    ACTIVE_STATUSES,
    AccidentTimestamp,
    DetectionDocument,
    DetectionStatus,
    GeoPoint,
    LocationSource,
)
from app.modules.detection.processor import (
    AnalysisResult,
    DetectionParams,
    VideoProcessingError,
    analyze_video,
)
from app.modules.detection.repository import DetectionRepository, DetectionSort
from app.modules.detection.schemas import (
    AccidentLocation,
    AccidentLocationsResponse,
    AccidentMapPoint,
    AdminDashboardResponse,
    AdminDashboardSummary,
    DailyActivity,
    DashboardSummary,
    DetectionDetailsResponse,
    DetectionStatsResponse,
    ModelStatusResponse,
    TopReporter,
    UserDashboardResponse,
)
from app.modules.notifications.models import NotificationType
from app.modules.notifications.service import NotificationService
from app.modules.users.models import UserDocument
from app.modules.users.repository import UserRepository
from app.modules.videos.models import VideoDocument
from app.modules.videos.repository import VideoRepository

logger = get_logger("accident_detection")

# Remote videos are only fetched from the storage provider the upload module writes to.
ALLOWED_REMOTE_VIDEO_HOSTS = ("res.cloudinary.com",)
LOCAL_UPLOADS_DIR = Path("uploads")
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
MAP_PREVIEW_POINTS = 100

_job_slots: asyncio.Semaphore | None = None


def _get_job_slots() -> asyncio.Semaphore:
    global _job_slots
    if _job_slots is None:
        _job_slots = asyncio.Semaphore(get_settings().DETECTION_MAX_CONCURRENT_JOBS)
    return _job_slots


class DetectionService:
    def __init__(self, detections: DetectionRepository, storage: StorageAdapter | None = None):
        self.detections = detections
        self.storage = storage

    def _get_storage(self) -> StorageAdapter:
        if self.storage is None:
            self.storage = get_storage_adapter()
        return self.storage

    # ------------------------------------------------------------------ API-facing operations

    async def start(
        self, video: VideoDocument, user: UserDocument, *, force: bool = False
    ) -> tuple[DetectionDocument, bool]:
        """Start a run for an owned video, or return its stored result.

        Returns (result, newly_started). A completed result is kept as the record unless `force`.
        """
        model = get_accident_model()  # 503 before touching the database if no model is loaded
        settings = get_settings()
        fresh = DetectionDocument(
            video_id=video.id,
            user_id=user.id,
            model_name=model.name,
            model_source=_model_source(model),
            confidence_threshold=settings.ACCIDENT_CONF_THRESHOLD,
            sample_fps=settings.DETECTION_SAMPLE_FPS,
        )
        stale_before = utc_now() - timedelta(seconds=settings.DETECTION_JOB_TIMEOUT_SECONDS)
        current, previous, started = await self.detections.start_run(
            fresh, stale_before=stale_before, force=force
        )
        if started:
            logger.info("accident_detection_queued", video_id=video.id_str, run_id=current.run_id)
            await publish_event(
                RealtimeEvent.DETECTION_QUEUED,
                current.id,
                _event_payload(current, video),
                users=[current.user_id],
            )
            if previous and previous.processed_video_key:
                await self._delete_processed_video(previous.processed_video_key)
        else:
            logger.info(
                "accident_detection_not_restarted",
                video_id=video.id_str,
                status=current.detection_status.value,
            )
        return current, started

    async def get_result(self, video: VideoDocument) -> DetectionDocument:
        """Stored result for a video (callers check video ownership first)."""
        result = await self.detections.get_for_video(video.id)
        if result is None:
            raise ResourceNotFoundError(
                message="This video has not been checked for accidents yet."
            )
        return result

    # ------------------------------------------------------------------ lists and admin views

    async def list_with_details(
        self, filters: MongoDocument, pagination: PaginationParams, *, newest_first: bool
    ) -> PaginatedResponse[DetectionDetailsResponse]:
        items, total = await self.detections.list_with_details(
            filters, skip=pagination.offset, limit=pagination.limit, newest_first=newest_first
        )
        return PaginatedResponse.create(
            [DetectionDetailsResponse.from_joined(item) for item in items], total, pagination
        )

    async def admin_list(
        self,
        filters: MongoDocument,
        pagination: PaginationParams,
        *,
        sort: DetectionSort,
        search: str | None = None,
    ) -> PaginatedResponse[DetectionDetailsResponse]:
        """Admin detection list: every detail plus alert counts, searchable."""
        if search and search.strip():
            filters = {"$and": [filters, await self.detections.search_filter(search)]}
        items, total = await self.detections.list_with_details(
            filters,
            skip=pagination.offset,
            limit=pagination.limit,
            sort=sort,
            with_alerts=True,
        )
        return PaginatedResponse.create(
            [DetectionDetailsResponse.from_joined(item) for item in items], total, pagination
        )

    async def list_ongoing(
        self, pagination: PaginationParams, *, user_id: ObjectId | None = None
    ) -> PaginatedResponse[DetectionDetailsResponse]:
        """Pending and processing runs, oldest first (queue order); one user's or everyone's."""
        filters = self.detections.build_filters(statuses=list(ACTIVE_STATUSES), user_id=user_id)
        return await self.list_with_details(filters, pagination, newest_first=False)

    @staticmethod
    def _day_window(days: int, timezone: str) -> tuple[date, datetime]:
        """First calendar day of the window and its start instant, in `timezone`."""
        tz = ZoneInfo(timezone)
        first_day = datetime.now(tz).date() - timedelta(days=days - 1)
        return first_day, datetime.combine(first_day, datetime.min.time(), tzinfo=tz)

    @staticmethod
    def _fill_activity(
        rows: list[MongoDocument], first_day: date, days: int
    ) -> list[DailyActivity]:
        """One entry per day (oldest first), zeros for days without checks."""
        per_day = {row["_id"]: row for row in rows}
        activity = []
        for offset in range(days):
            day = (first_day + timedelta(days=offset)).isoformat()
            row = per_day.get(day, {})
            activity.append(
                DailyActivity(
                    date=day,
                    checks=row.get("checks", 0),
                    accidents=row.get("accidents", 0),
                    failed=row.get("failed", 0),
                )
            )
        return activity

    @staticmethod
    def _round_confidence(summary: DashboardSummary) -> None:
        if summary.highest_confidence is not None:
            summary.highest_confidence = round(summary.highest_confidence, 4)

    async def user_dashboard(
        self,
        user_id: ObjectId,
        videos: VideoRepository,
        *,
        recent_limit: int,
        days: int,
        timezone: str,
    ) -> UserDashboardResponse:
        """Everything the user's dashboard shows, gathered concurrently."""
        first_day, since = self._day_window(days, timezone)
        page = PaginationParams(page=1, page_size=recent_limit)
        mine = {"user_id": user_id}
        completed = self.detections.build_filters(status=DetectionStatus.COMPLETED, user_id=user_id)

        summary_raw, total_videos, unchecked, activity_raw = await asyncio.gather(
            self.detections.summary(mine),
            videos.collection.count_documents({"owner_id": user_id}),
            self.detections.count_unchecked_videos(user_id),
            self.detections.daily_activity(mine, since=since, timezone=timezone),
        )
        recent, accidents, ongoing, points = await asyncio.gather(
            self.list_with_details(completed, page, newest_first=True),
            self.list_with_details(
                {**completed, "accident_detected": True}, page, newest_first=True
            ),
            self.list_ongoing(page, user_id=user_id),
            self.admin_map(mine, limit=100),
        )

        summary = DashboardSummary.model_validate(
            {**summary_raw, "total_videos": total_videos, "unchecked_videos": unchecked}
        )
        self._round_confidence(summary)
        return UserDashboardResponse(
            summary=summary,
            recent_completed=recent.items,
            recent_accidents=accidents.items,
            ongoing=ongoing.items,
            accident_locations=points,
            activity=self._fill_activity(activity_raw, first_day, days),
            timezone=timezone,
        )

    async def admin_dashboard(
        self,
        videos: VideoRepository,
        users: UserRepository,
        *,
        recent_limit: int,
        days: int,
        timezone: str,
        list_filters: MongoDocument | None = None,
        list_pagination: PaginationParams | None = None,
        list_sort: DetectionSort = "newest",
        list_search: str | None = None,
    ) -> AdminDashboardResponse:
        """System-wide overview for the admin dashboard, gathered concurrently."""
        first_day, since = self._day_window(days, timezone)
        page = PaginationParams(page=1, page_size=recent_limit)
        completed = self.detections.build_filters(status=DetectionStatus.COMPLETED)
        failed = self.detections.build_filters(status=DetectionStatus.FAILED)

        summary_raw, total_videos, unchecked, total_users, activity_raw = await asyncio.gather(
            self.detections.summary({}),
            videos.collection.count_documents({}),
            self.detections.count_unchecked_videos(),
            users.collection.count_documents({"role": {"$ne": UserRole.ADMIN.value}}),
            self.detections.daily_activity({}, since=since, timezone=timezone),
        )
        recent_accidents, recent_completed, recent_failed = await asyncio.gather(
            self.list_with_details(
                {**completed, "accident_detected": True}, page, newest_first=True
            ),
            self.list_with_details(completed, page, newest_first=True),
            self.list_with_details(failed, page, newest_first=True),
        )
        ongoing, reporters, points, detections = await asyncio.gather(
            self.list_ongoing(page),
            self.detections.top_reporters(limit=recent_limit),
            self.admin_map({}, limit=MAP_PREVIEW_POINTS),
            self.admin_list(
                list_filters or {},
                list_pagination or PaginationParams(),
                sort=list_sort,
                search=list_search,
            ),
        )

        summary = AdminDashboardSummary.model_validate(
            {
                **summary_raw,
                "total_videos": total_videos,
                "unchecked_videos": unchecked,
                "total_users": total_users,
                "active_users": summary_raw.get("users", 0),
            }
        )
        self._round_confidence(summary)
        if summary.completed:
            summary.accident_rate = round(summary.accidents_detected / summary.completed, 4)
        return AdminDashboardResponse(
            summary=summary,
            model=ModelStatusResponse.model_validate(model_status()),
            recent_accidents=recent_accidents.items,
            recent_completed=recent_completed.items,
            recent_failed=recent_failed.items,
            ongoing=ongoing.items,
            top_reporters=[TopReporter.from_raw(r) for r in reporters],
            accident_locations=points,
            activity=self._fill_activity(activity_raw, first_day, days),
            timezone=timezone,
            detections=detections,
        )

    async def accident_locations(
        self, viewer_id: ObjectId, filters: MongoDocument, *, limit: int
    ) -> AccidentLocationsResponse:
        items, total = await self.detections.located_accidents(filters, limit=limit)
        return AccidentLocationsResponse(
            total=total, locations=[AccidentLocation.from_raw(i, viewer_id) for i in items]
        )

    async def admin_get(self, detection_id: str) -> DetectionDetailsResponse:
        object_id = parse_object_id(detection_id)
        raw = (
            await self.detections.get_with_details(object_id, with_alerts=True)
            if object_id
            else None
        )
        if raw is None:
            raise ResourceNotFoundError(resource="Detection result", identifier=detection_id)
        return DetectionDetailsResponse.from_joined(raw)

    async def admin_map(self, filters: MongoDocument, *, limit: int) -> list[AccidentMapPoint]:
        points = await self.detections.accident_points(filters, limit=limit)
        return [AccidentMapPoint.from_joined(p) for p in points]

    async def admin_stats(self, filters: MongoDocument) -> DetectionStatsResponse:
        return DetectionStatsResponse.model_validate(await self.detections.stats(filters))

    # ------------------------------------------------------------------ background job

    async def run(self, detection: DetectionDocument, video: VideoDocument) -> None:
        """Process one run end to end. Never raises: failures are stored on the document."""
        run_id = detection.run_id
        log = logger.bind(video_id=video.id_str, run_id=run_id)
        async with _get_job_slots():
            if not await self._update(
                detection.id,
                run_id,
                {"detection_status": DetectionStatus.PROCESSING.value, "started_at": utc_now()},
                RealtimeEvent.DETECTION_PROCESSING,
            ):
                log.info("accident_detection_superseded_before_start")
                return
            log.info("accident_detection_started")
            try:
                model = get_accident_model()
                settings = get_settings()
                params = DetectionParams(
                    confidence_threshold=settings.ACCIDENT_CONF_THRESHOLD,
                    sample_fps=settings.DETECTION_SAMPLE_FPS,
                    event_gap_seconds=settings.DETECTION_EVENT_GAP_SECONDS,
                    min_hits=settings.DETECTION_MIN_HITS,
                )
                with tempfile.TemporaryDirectory(
                    prefix="saferoad-detect-", ignore_cleanup_errors=True
                ) as tmp:
                    workdir = Path(tmp)
                    source = await self._materialize_video(video, workdir)
                    result = await asyncio.to_thread(
                        analyze_video,
                        source,
                        model,
                        params,
                        annotated_stem=(
                            workdir / "annotated" if settings.DETECTION_SAVE_ANNOTATED else None
                        ),
                        progress=self._progress_reporter(detection.id, run_id),
                    )
                    processed_key, processed_url = await self._store_annotated(result, video)
                await self._complete(detection.id, run_id, result, processed_key, processed_url)
                log.info(
                    "accident_detection_completed",
                    accident_detected=result.accident_detected,
                    confidence=result.confidence_score,
                    events=len(result.events),
                    frames_analyzed=result.frames_analyzed,
                )
            except VideoProcessingError as err:
                log.warning("accident_detection_failed", reason=err.message)
                await self._fail(detection.id, run_id, err.message)
            except Exception as err:
                log.exception("accident_detection_crashed", error=type(err).__name__)
                message = getattr(err, "message", None) or "Unexpected error while processing."
                await self._fail(detection.id, run_id, str(message))

    def _progress_reporter(self, detection_id: ObjectId, run_id: str) -> Callable[[float], None]:
        """Build a thread-safe callback that records progress without blocking inference."""
        loop = asyncio.get_running_loop()

        def report(fraction: float) -> None:
            asyncio.run_coroutine_threadsafe(
                self._update(
                    detection_id,
                    run_id,
                    {"progress": round(fraction, 3)},
                    RealtimeEvent.DETECTION_PROGRESS,
                ),
                loop,
            )

        return report

    async def _materialize_video(self, video: VideoDocument, workdir: Path) -> Path:
        """Return a local file for the video, streaming remote objects to disk in chunks."""
        url = video.url
        if url.startswith("/uploads/"):
            return await asyncio.to_thread(_local_video_path, video.storage_key)

        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in ALLOWED_REMOTE_VIDEO_HOSTS:
            raise VideoProcessingError("The video is stored in an unsupported location.")

        max_bytes = get_settings().VIDEO_MAX_UPLOAD_BYTES
        suffix = Path(parsed.path).suffix[:10] or ".mp4"
        target = workdir / f"source{suffix}"
        written = 0
        try:
            async with get_http_client().stream("GET", url, follow_redirects=True) as response:
                if response.status_code != 200:
                    raise VideoProcessingError(
                        f"Could not download the video from storage (HTTP {response.status_code})."
                    )
                with target.open("wb") as fh:
                    async for chunk in response.aiter_bytes(DOWNLOAD_CHUNK_BYTES):
                        written += len(chunk)
                        if written > max_bytes:
                            raise VideoProcessingError("The stored video exceeds the size limit.")
                        fh.write(chunk)
        except VideoProcessingError:
            raise
        except Exception as err:
            logger.warning("video_download_failed", error=type(err).__name__)
            raise VideoProcessingError("Could not download the video from storage.") from err
        if written == 0:
            raise VideoProcessingError("The stored video is empty.")
        return target

    async def _store_annotated(
        self, result: AnalysisResult, video: VideoDocument
    ) -> tuple[str | None, str | None]:
        path = result.annotated_video_path
        if path is None or not path.is_file():
            return None, None
        try:
            # The annotated video is sampled at DETECTION_SAMPLE_FPS, so it is much smaller than
            # the source; it is uploaded with the existing storage adapter.
            content = await asyncio.to_thread(path.read_bytes)
            stored = await self._get_storage().save_file(
                f"{Path(video.filename).stem}-annotated{path.suffix}",
                content,
                result.annotated_content_type or "video/mp4",
            )
            return stored.key, stored.url
        except Exception as err:
            # Detection results are still valid without the annotated copy.
            logger.warning("annotated_video_upload_failed", error=type(err).__name__)
            result.warnings.append("The annotated video could not be saved.")
            return None, None

    async def _delete_processed_video(self, key: str) -> None:
        try:
            await self._get_storage().delete_file(key)
        except Exception as err:
            logger.warning("annotated_video_delete_failed", key=key, error=type(err).__name__)

    async def _complete(
        self,
        detection_id: ObjectId,
        run_id: str,
        result: AnalysisResult,
        processed_key: str | None,
        processed_url: str | None,
    ) -> None:
        fields: MongoDocument = {"location": None, "location_name": None, "location_source": None}
        if result.accident_detected:
            settings = get_settings()
            fields = {
                "location": GeoPoint.from_lat_lng(
                    settings.DEFAULT_ACCIDENT_LATITUDE, settings.DEFAULT_ACCIDENT_LONGITUDE
                ).model_dump(),
                "location_name": settings.DEFAULT_ACCIDENT_LOCATION_NAME,
                "location_source": LocationSource.DEFAULT.value,
            }
        updated = await self._update(
            detection_id,
            run_id,
            {
                **fields,
                "detection_status": DetectionStatus.COMPLETED.value,
                "accident_detected": result.accident_detected,
                "confidence_score": result.confidence_score,
                "accident_timestamps": [
                    AccidentTimestamp(
                        start_seconds=e.start_seconds,
                        end_seconds=e.end_seconds,
                        peak_seconds=e.peak_seconds,
                        confidence=e.peak_confidence,
                        frame_hits=e.hit_count,
                    ).model_dump()
                    for e in result.events
                ],
                "processed_video_path": processed_url,
                "processed_video_key": processed_key,
                "progress": 1.0,
                "warnings": result.warnings,
                "video_duration_seconds": result.duration_seconds,
                "frames_analyzed": result.frames_analyzed,
                "completed_at": utc_now(),
            },
            RealtimeEvent.DETECTION_COMPLETED,
        )
        if updated is None and processed_key:
            # Superseded by a newer run: do not leave an orphaned annotated video behind.
            await self._delete_processed_video(processed_key)
        if updated is not None and result.accident_detected:
            await self._notify_accident(updated)

    async def _notify_accident(self, detection: DetectionDocument) -> None:
        video = await self.detections.db["videos"].find_one(
            {"_id": detection.video_id}, {"filename": 1}
        )
        filename = (video or {}).get("filename", "an uploaded video")
        first = (
            detection.accident_timestamps[0].start_seconds if detection.accident_timestamps else 0
        )
        await NotificationService(self.detections.db).notify_owner_and_admins(
            detection.user_id,
            kind=NotificationType.VIDEO_ACCIDENT,
            title=f"Accident detected in {filename}",
            message=(
                f"{len(detection.accident_timestamps)} accident event(s) found, first at "
                f"{int(first // 60):02d}:{int(first % 60):02d} "
                f"({(detection.confidence_score or 0):.0%} confidence)."
            ),
            data={
                "detectionId": detection.id_str,
                "videoId": str(detection.video_id),
                "confidence": detection.confidence_score,
            },
        )

    async def _fail(self, detection_id: ObjectId, run_id: str, message: str) -> None:
        await self._update(
            detection_id,
            run_id,
            {
                "detection_status": DetectionStatus.FAILED.value,
                "error_message": message,
                "completed_at": utc_now(),
            },
            RealtimeEvent.DETECTION_FAILED,
        )

    async def _update(
        self, detection_id: ObjectId, run_id: str, fields: MongoDocument, event: RealtimeEvent
    ) -> DetectionDocument | None:
        """Update the run (if it still owns the document) and notify admin dashboards."""
        updated = await self.detections.update_run(detection_id, run_id, fields)
        if updated is not None:
            await publish_event(event, updated.id, _event_payload(updated), users=[updated.user_id])
        return updated


def _event_payload(
    detection: DetectionDocument, video: VideoDocument | None = None
) -> dict[str, object]:
    """Small summary for real-time listeners; pages refetch full data through the API."""
    payload: dict[str, object] = {
        "detectionId": detection.id,
        "videoId": detection.video_id,
        "userId": detection.user_id,
        "status": detection.detection_status.value,
        "progress": detection.progress,
        "accidentDetected": detection.accident_detected,
        "confidenceScore": detection.confidence_score,
    }
    if video is not None:
        payload["videoFilename"] = video.filename
    return payload


def _local_video_path(storage_key: str) -> Path:
    """Resolve a LocalStorageAdapter key inside the uploads directory (no path traversal)."""
    base = LOCAL_UPLOADS_DIR.resolve()
    path = (base / storage_key).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise VideoProcessingError("The uploaded video file could not be found.")
    return path


def _model_source(model: AccidentModel) -> str | None:
    card = model.model_card or {}
    dataset = card.get("dataset")
    return str(dataset) if dataset else None
