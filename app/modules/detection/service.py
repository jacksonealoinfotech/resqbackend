"""Accident detection workflow: start a run, process it in the background, read results."""

import asyncio
import tempfile
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from bson import ObjectId

from app.common.utils import utc_now
from app.core.config import get_settings
from app.core.exceptions import ResourceNotFoundError
from app.core.logging import get_logger
from app.infrastructure.http.client import get_http_client
from app.infrastructure.storage.adapter import StorageAdapter, get_storage_adapter
from app.modules.detection.model import AccidentModel, get_accident_model
from app.modules.detection.models import AccidentTimestamp, DetectionDocument, DetectionStatus
from app.modules.detection.processor import (
    AnalysisResult,
    DetectionParams,
    VideoProcessingError,
    analyze_video,
)
from app.modules.detection.repository import DetectionRepository
from app.modules.users.models import UserDocument
from app.modules.videos.models import VideoDocument

logger = get_logger("accident_detection")

# Remote videos are only fetched from the storage provider the upload module writes to.
ALLOWED_REMOTE_VIDEO_HOSTS = ("res.cloudinary.com",)
LOCAL_UPLOADS_DIR = Path("uploads")
DOWNLOAD_CHUNK_BYTES = 1024 * 1024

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
        self, video: VideoDocument, user: UserDocument
    ) -> tuple[DetectionDocument, bool]:
        """Create a pending run for an owned video. Returns (result, newly_started)."""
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
            fresh, stale_before=stale_before
        )
        if started:
            logger.info("accident_detection_queued", video_id=video.id_str, run_id=current.run_id)
            if previous and previous.processed_video_key:
                await self._delete_processed_video(previous.processed_video_key)
        else:
            logger.info("accident_detection_already_running", video_id=video.id_str)
        return current, started

    async def get_result(self, video: VideoDocument) -> DetectionDocument:
        result = await self.detections.get_for_video(video.id)
        if result is None:
            raise ResourceNotFoundError(
                message="This video has not been checked for accidents yet."
            )
        return result

    # ------------------------------------------------------------------ background job

    async def run(self, detection: DetectionDocument, video: VideoDocument) -> None:
        """Process one run end to end. Never raises: failures are stored on the document."""
        run_id = detection.run_id
        log = logger.bind(video_id=video.id_str, run_id=run_id)
        async with _get_job_slots():
            if not await self.detections.update_run(
                detection.id,
                run_id,
                {"detection_status": DetectionStatus.PROCESSING.value, "started_at": utc_now()},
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
                self.detections.update_run(detection_id, run_id, {"progress": round(fraction, 3)}),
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
        updated = await self.detections.update_run(
            detection_id,
            run_id,
            {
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
        )
        if updated is None and processed_key:
            # Superseded by a newer run: do not leave an orphaned annotated video behind.
            await self._delete_processed_video(processed_key)

    async def _fail(self, detection_id: ObjectId, run_id: str, message: str) -> None:
        await self.detections.update_run(
            detection_id,
            run_id,
            {
                "detection_status": DetectionStatus.FAILED.value,
                "error_message": message,
                "completed_at": utc_now(),
            },
        )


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
