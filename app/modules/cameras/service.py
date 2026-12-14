"""Camera linking, monitoring control, live incidents and alerts."""

import asyncio
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.common.utils import utc_now
from app.common.validators import parse_object_id
from app.core.config import get_settings
from app.core.exceptions import (
    BadRequestError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from app.core.logging import get_logger
from app.core.pagination import PaginatedResponse, PaginationParams
from app.infrastructure.realtime.events import RealtimeEvent
from app.infrastructure.realtime.hub import publish_event
from app.modules.cameras.models import (
    CameraDocument,
    CameraStatus,
    IncidentDocument,
    IncidentLocationSource,
    IncidentStatus,
)
from app.modules.cameras.monitor import IncidentSignal
from app.modules.cameras.repository import CameraRepository, IncidentRepository
from app.modules.cameras.schemas import (
    STALE_AFTER,
    CameraCreateRequest,
    CameraResponse,
    CameraSummaryResponse,
    CameraTestResponse,
    CameraUpdateRequest,
    IncidentResponse,
    IncidentUpdateRequest,
)
from app.modules.cameras.streams import StreamError, probe_stream
from app.modules.detection import model as accident_model
from app.modules.detection.models import GeoPoint
from app.modules.notifications.models import NotificationType
from app.modules.notifications.service import NotificationService
from app.modules.users.models import UserDocument

logger = get_logger("cameras")
SUMMARY_TIMEZONE = ZoneInfo("Asia/Kolkata")


class CameraService:
    def __init__(self, db: AsyncDatabase[MongoDocument]) -> None:
        self.db = db
        self.cameras = CameraRepository(db)
        self.incidents = IncidentRepository(db)

    # ------------------------------------------------------------------ cameras

    async def create(
        self, owner_id: ObjectId, linked_by: UserDocument, data: CameraCreateRequest
    ) -> CameraDocument:
        camera = CameraDocument(
            owner_id=owner_id,
            linked_by=linked_by.id,
            name=data.name,
            stream_url=data.stream_url,
            monitoring_enabled=data.monitoring_enabled,
            location=_point(data.latitude, data.longitude),
            location_name=data.location_name,
            status=CameraStatus.CONNECTING if data.monitoring_enabled else CameraStatus.IDLE,
        )
        await self.cameras.insert(camera)
        logger.info("camera_linked", camera_id=camera.id_str, owner_id=str(owner_id))
        await self._publish(RealtimeEvent.CAMERA_LINKED, camera)
        return camera

    async def resolve_owner(self, owner_id: str | None, admin: UserDocument) -> ObjectId:
        if owner_id is None:
            return admin.id
        object_id = parse_object_id(owner_id)
        if object_id is None or not await self.db["users"].count_documents(
            {"_id": object_id}, limit=1
        ):
            raise BadRequestError("ownerId does not match an existing account.")
        return object_id

    async def get(
        self, camera_id: str, user: UserDocument, *, admin: bool = False
    ) -> CameraDocument:
        object_id = parse_object_id(camera_id)
        camera = await self.cameras.get_by_id(object_id) if object_id else None
        if camera is None:
            raise ResourceNotFoundError(resource="Camera", identifier=camera_id)
        if not admin and camera.owner_id != user.id:
            raise PermissionDeniedError("You do not have access to this camera.")
        return camera

    async def list_cameras(
        self,
        filters: MongoDocument,
        pagination: PaginationParams,
        *,
        search: str | None,
        with_owner: bool = False,
    ) -> PaginatedResponse[CameraResponse]:
        items, total = await self.cameras.list_page(
            filters, search=search, skip=pagination.offset, limit=pagination.limit
        )
        owners = await self._owners([c.owner_id for c in items]) if with_owner else {}
        return PaginatedResponse.create(
            [CameraResponse.from_document(c, owners.get(c.owner_id)) for c in items],
            total,
            pagination,
        )

    async def response(self, camera: CameraDocument, *, with_owner: bool) -> CameraResponse:
        owners = await self._owners([camera.owner_id]) if with_owner else {}
        return CameraResponse.from_document(camera, owners.get(camera.owner_id))

    async def update(self, camera: CameraDocument, data: CameraUpdateRequest) -> CameraDocument:
        fields: dict[str, Any] = {}
        changes = data.model_dump(exclude_unset=True, exclude_none=True)
        if "name" in changes:
            fields["name"] = data.name
        if data.stream_url is not None and data.stream_url != camera.stream_url:
            fields["stream_url"] = data.stream_url
            fields["config_version"] = camera.config_version + 1  # restarts the monitor
        if data.clear_location:
            fields.update(location=None, location_name=None)
        elif data.latitude is not None and data.longitude is not None:
            point = _point(data.latitude, data.longitude)
            fields["location"] = point.model_dump() if point else None
        if "location_name" in changes and not data.clear_location:
            fields["location_name"] = data.location_name
        if data.monitoring_enabled is not None:
            fields.update(self._monitoring_fields(data.monitoring_enabled))
        if not fields:
            return camera
        updated = await self.cameras.update_fields(camera.id, fields)
        if updated is None:
            raise ResourceNotFoundError(resource="Camera", identifier=camera.id_str)
        await self._publish(RealtimeEvent.CAMERA_UPDATED, updated)
        return updated

    async def set_monitoring(self, camera: CameraDocument, enabled: bool) -> CameraDocument:
        if camera.monitoring_enabled == enabled:
            return camera
        updated = await self.cameras.update_fields(camera.id, self._monitoring_fields(enabled))
        if updated is None:
            raise ResourceNotFoundError(resource="Camera", identifier=camera.id_str)
        await self._publish(RealtimeEvent.CAMERA_UPDATED, updated)
        return updated

    @staticmethod
    def _monitoring_fields(enabled: bool) -> dict[str, Any]:
        return {
            "monitoring_enabled": enabled,
            "status": (CameraStatus.CONNECTING if enabled else CameraStatus.IDLE).value,
            "status_message": None,
        }

    async def delete(self, camera: CameraDocument) -> None:
        await self.cameras.collection.delete_one({"_id": camera.id})
        logger.info("camera_unlinked", camera_id=camera.id_str)
        await self._publish(RealtimeEvent.CAMERA_UNLINKED, camera)

    async def test_stream(self, url: str) -> CameraTestResponse:
        timeout = get_settings().CAMERA_OPEN_TIMEOUT_SECONDS * 2 + 5
        try:
            info = await asyncio.wait_for(asyncio.to_thread(probe_stream, url), timeout)
            return CameraTestResponse(reachable=True, **info)
        except StreamError as err:
            return CameraTestResponse(reachable=False, error=err.message)
        except TimeoutError:
            return CameraTestResponse(reachable=False, error="The camera did not respond in time.")

    async def summary(self, owner_id: ObjectId | None) -> CameraSummaryResponse:
        match: MongoDocument = {"owner_id": owner_id} if owner_id else {}
        today = datetime.combine(
            datetime.now(SUMMARY_TIMEZONE).date(), time.min, tzinfo=SUMMARY_TIMEZONE
        )
        cameras, incidents = await asyncio.gather(
            self.cameras.counts(match, stale_before=utc_now() - STALE_AFTER),
            self.incidents.counts(match, today_start=today),
        )
        available = accident_model.model_status()["available"]
        return CameraSummaryResponse.model_validate(
            {**cameras, **incidents, "monitoring_available": available}
        )

    # ------------------------------------------------------------------ incidents

    async def create_incident(
        self, camera: CameraDocument, signal: IncidentSignal, model_name: str | None
    ) -> IncidentDocument:
        """Persist a confirmed live accident, then alert the owner and every admin."""
        settings = get_settings()
        if camera.location is not None:
            location, name, source = (
                camera.location,
                camera.location_name,
                IncidentLocationSource.CAMERA,
            )
        else:
            location = GeoPoint.from_lat_lng(
                settings.DEFAULT_ACCIDENT_LATITUDE, settings.DEFAULT_ACCIDENT_LONGITUDE
            )
            name, source = settings.DEFAULT_ACCIDENT_LOCATION_NAME, IncidentLocationSource.DEFAULT
        incident = IncidentDocument(
            camera_id=camera.id,
            owner_id=camera.owner_id,
            camera_name=camera.name,
            detected_at=utc_now(),
            confidence=signal.confidence,
            frame_hits=signal.frame_hits,
            window_seconds=signal.window_seconds,
            location=location,
            location_name=name,
            location_source=source,
            snapshot=signal.snapshot_jpeg,
            model_name=model_name,
        )
        await self.incidents.insert(incident)
        await self.cameras.record_incident(camera.id, incident.detected_at)
        logger.warning(
            "camera_incident_created",
            incident_id=incident.id_str,
            camera_id=camera.id_str,
            confidence=incident.confidence,
        )
        payload = IncidentResponse.from_document(incident).model_dump(mode="json", by_alias=True)
        await publish_event(
            RealtimeEvent.INCIDENT_DETECTED, incident.id, payload, users=[camera.owner_id]
        )
        await NotificationService(self.db).notify_owner_and_admins(
            camera.owner_id,
            kind=NotificationType.CAMERA_ACCIDENT,
            title=f"Accident detected on {camera.name}",
            message=(
                f"Possible road accident seen by camera '{camera.name}' "
                f"({incident.confidence:.0%} confidence, {name})."
            ),
            data={
                "incidentId": incident.id_str,
                "cameraId": camera.id_str,
                "confidence": incident.confidence,
                "latitude": location.latitude,
                "longitude": location.longitude,
            },
        )
        return incident

    async def list_incidents(
        self,
        filters: MongoDocument,
        pagination: PaginationParams,
        *,
        admin: bool = False,
    ) -> PaginatedResponse[IncidentResponse]:
        items, total = await self.incidents.list_page(
            filters, skip=pagination.offset, limit=pagination.limit
        )
        owners = await self._owners([i.owner_id for i in items]) if admin else {}
        return PaginatedResponse.create(
            [IncidentResponse.from_document(i, owners.get(i.owner_id), admin=admin) for i in items],
            total,
            pagination,
        )

    async def get_incident(
        self, incident_id: str, user: UserDocument, *, admin: bool = False
    ) -> IncidentDocument:
        object_id = parse_object_id(incident_id)
        incident = await self.incidents.get_without_snapshot(object_id) if object_id else None
        if incident is None:
            raise ResourceNotFoundError(resource="Incident", identifier=incident_id)
        if not admin and incident.owner_id != user.id:
            raise PermissionDeniedError("You do not have access to this incident.")
        return incident

    async def incident_response(
        self, incident: IncidentDocument, *, admin: bool
    ) -> IncidentResponse:
        owners = await self._owners([incident.owner_id]) if admin else {}
        return IncidentResponse.from_document(incident, owners.get(incident.owner_id), admin=admin)

    async def snapshot(self, incident_id: str, user: UserDocument, *, admin: bool = False) -> bytes:
        object_id = parse_object_id(incident_id)
        found = await self.incidents.snapshot(object_id) if object_id else None
        if found is None:
            raise ResourceNotFoundError(resource="Incident", identifier=incident_id)
        owner_id, image = found
        if not admin and owner_id != user.id:
            raise PermissionDeniedError("You do not have access to this incident.")
        if not image:
            raise ResourceNotFoundError(message="This incident has no snapshot.")
        return image

    async def update_incident(
        self, incident: IncidentDocument, data: IncidentUpdateRequest, user: UserDocument
    ) -> IncidentDocument:
        await self.incidents.collection.update_one(
            {"_id": incident.id},
            {
                "$set": {
                    "status": data.status.value,
                    "status_note": data.note,
                    "status_updated_by": user.id,
                    "status_updated_at": utc_now(),
                    "updated_at": utc_now(),
                }
            },
        )
        updated = await self.incidents.get_without_snapshot(incident.id)
        assert updated is not None
        await publish_event(
            RealtimeEvent.INCIDENT_UPDATED,
            updated.id,
            {"incidentId": updated.id, "cameraId": updated.camera_id, "status": data.status.value},
            users=[updated.owner_id],
        )
        return updated

    # ------------------------------------------------------------------ helpers

    async def _owners(self, ids: list[ObjectId]) -> dict[ObjectId, dict[str, Any]]:
        if not ids:
            return {}
        cursor = self.db["users"].find(
            {"_id": {"$in": list(set(ids))}}, {"full_name": 1, "email": 1}
        )
        return {doc["_id"]: doc async for doc in cursor}

    async def _publish(self, event: RealtimeEvent, camera: CameraDocument) -> None:
        await publish_event(
            event,
            camera.id,
            {
                "cameraId": camera.id,
                "ownerId": camera.owner_id,
                "name": camera.name,
                "monitoringEnabled": camera.monitoring_enabled,
            },
            users=[camera.owner_id],
        )


def _point(latitude: float | None, longitude: float | None) -> GeoPoint | None:
    if latitude is None or longitude is None:
        return None
    return GeoPoint.from_lat_lng(latitude, longitude)


def incident_filters(
    *,
    owner_id: ObjectId | None = None,
    camera_id: ObjectId | None = None,
    status: IncidentStatus | None = None,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
) -> MongoDocument:
    filters: MongoDocument = {}
    if owner_id is not None:
        filters["owner_id"] = owner_id
    if camera_id is not None:
        filters["camera_id"] = camera_id
    if status is not None:
        filters["status"] = status.value
    window: dict[str, datetime] = {}
    if from_date is not None:
        window["$gte"] = from_date
    if to_date is not None:
        window["$lte"] = to_date
    if window:
        filters["detected_at"] = window
    return filters


def camera_age(camera: CameraDocument) -> float | None:
    """Seconds since the camera's last incident (keeps the cooldown across restarts)."""
    if camera.last_incident_at is None:
        return None
    return max((utc_now() - camera.last_incident_at) / timedelta(seconds=1), 0.0)
