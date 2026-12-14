"""Camera endpoints: `/api/v1/cameras` (own cameras) and `/api/v1/admin/cameras` (all cameras)."""

from datetime import UTC, datetime
from typing import Annotated, Any

from bson import ObjectId
from fastapi import APIRouter, Depends, Query, Response, status
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.common.validators import parse_object_id
from app.core.exceptions import BadRequestError
from app.core.pagination import PaginatedResponse, PaginationParams
from app.core.responses import MessageResponse, SuccessResponse
from app.db.mongo import get_db
from app.modules.auth.dependencies import require_active_user, require_admin
from app.modules.cameras.models import IncidentStatus
from app.modules.cameras.schemas import (
    AdminCameraCreateRequest,
    CameraCreateRequest,
    CameraResponse,
    CameraSummaryResponse,
    CameraTestRequest,
    CameraTestResponse,
    CameraUpdateRequest,
    IncidentResponse,
    IncidentUpdateRequest,
)
from app.modules.cameras.service import CameraService, incident_filters
from app.modules.users.models import UserDocument
from app.modules.videos.router import get_pagination

router = APIRouter(prefix="/cameras", tags=["Cameras"])
admin_router = APIRouter(prefix="/admin/cameras", tags=["Admin · Cameras"])


def get_camera_service(db: AsyncDatabase[MongoDocument] = Depends(get_db)) -> CameraService:
    return CameraService(db)


Me = Annotated[UserDocument, Depends(require_active_user)]
Admin = Annotated[UserDocument, Depends(require_admin)]
Service = Annotated[CameraService, Depends(get_camera_service)]
Page = Annotated[PaginationParams, Depends(get_pagination)]
Search = Annotated[str | None, Query(max_length=100, description="Camera name")]
JPEG: dict[int | str, dict[str, Any]] = {
    200: {"content": {"image/jpeg": {}}, "description": "Annotated JPEG snapshot"}
}


def _oid(raw: str | None, label: str) -> ObjectId | None:
    if raw is None:
        return None
    parsed = parse_object_id(raw)
    if parsed is None:
        raise BadRequestError(f"Invalid {label}: {raw}.")
    return parsed


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def get_incident_query(
    camera_id: Annotated[str | None, Query(alias="cameraId")] = None,
    incident_status: Annotated[IncidentStatus | None, Query(alias="status")] = None,
    from_date: Annotated[datetime | None, Query(alias="fromDate")] = None,
    to_date: Annotated[datetime | None, Query(alias="toDate")] = None,
) -> MongoDocument:
    return incident_filters(
        camera_id=_oid(camera_id, "camera ID"),
        status=incident_status,
        from_date=_utc(from_date),
        to_date=_utc(to_date),
    )


IncidentQuery = Annotated[MongoDocument, Depends(get_incident_query)]


# ====================================================================== user: own cameras


@router.get("/summary", response_model=SuccessResponse[CameraSummaryResponse])
async def my_camera_summary(me: Me, service: Service) -> SuccessResponse[CameraSummaryResponse]:
    """How many cameras I have linked, how many are online, and my incident counts."""
    return SuccessResponse(data=await service.summary(me.id))


@router.post("/test", response_model=SuccessResponse[CameraTestResponse])
async def test_camera(
    data: CameraTestRequest, _: Me, service: Service
) -> SuccessResponse[CameraTestResponse]:
    """Try to connect to a stream URL and read one frame before linking it."""
    return SuccessResponse(data=await service.test_stream(data.stream_url))


@router.get("/incidents", response_model=SuccessResponse[PaginatedResponse[IncidentResponse]])
async def my_incidents(
    me: Me, service: Service, pagination: Page, filters: IncidentQuery
) -> SuccessResponse[PaginatedResponse[IncidentResponse]]:
    """Accidents detected live on my cameras, newest first."""
    return SuccessResponse(
        data=await service.list_incidents({**filters, "owner_id": me.id}, pagination)
    )


@router.get("/incidents/{incident_id}", response_model=SuccessResponse[IncidentResponse])
async def my_incident(
    incident_id: str, me: Me, service: Service
) -> SuccessResponse[IncidentResponse]:
    incident = await service.get_incident(incident_id, me)
    return SuccessResponse(data=await service.incident_response(incident, admin=False))


@router.get("/incidents/{incident_id}/snapshot", response_class=Response, responses=JPEG)
async def my_incident_snapshot(incident_id: str, me: Me, service: Service) -> Response:
    image = await service.snapshot(incident_id, me)
    return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "private"})


@router.patch("/incidents/{incident_id}", response_model=SuccessResponse[IncidentResponse])
async def update_my_incident(
    incident_id: str, data: IncidentUpdateRequest, me: Me, service: Service
) -> SuccessResponse[IncidentResponse]:
    """Mark an incident acknowledged, resolved or a false alarm."""
    incident = await service.get_incident(incident_id, me)
    updated = await service.update_incident(incident, data, me)
    return SuccessResponse(data=await service.incident_response(updated, admin=False))


@router.get("", response_model=SuccessResponse[PaginatedResponse[CameraResponse]])
async def my_cameras(
    me: Me, service: Service, pagination: Page, search: Search = None
) -> SuccessResponse[PaginatedResponse[CameraResponse]]:
    return SuccessResponse(
        data=await service.list_cameras({"owner_id": me.id}, pagination, search=search)
    )


@router.post(
    "", response_model=SuccessResponse[CameraResponse], status_code=status.HTTP_201_CREATED
)
async def link_camera(
    data: CameraCreateRequest, me: Me, service: Service
) -> SuccessResponse[CameraResponse]:
    """Link a camera to my account. Monitoring starts automatically unless disabled."""
    camera = await service.create(me.id, me, data)
    return SuccessResponse(
        data=await service.response(camera, with_owner=False), message="Camera linked."
    )


@router.get("/{camera_id}", response_model=SuccessResponse[CameraResponse])
async def my_camera(camera_id: str, me: Me, service: Service) -> SuccessResponse[CameraResponse]:
    camera = await service.get(camera_id, me)
    return SuccessResponse(data=await service.response(camera, with_owner=False))


@router.patch("/{camera_id}", response_model=SuccessResponse[CameraResponse])
async def update_my_camera(
    camera_id: str, data: CameraUpdateRequest, me: Me, service: Service
) -> SuccessResponse[CameraResponse]:
    camera = await service.update(await service.get(camera_id, me), data)
    return SuccessResponse(data=await service.response(camera, with_owner=False))


@router.post("/{camera_id}/start", response_model=SuccessResponse[CameraResponse])
async def start_my_camera(
    camera_id: str, me: Me, service: Service
) -> SuccessResponse[CameraResponse]:
    camera = await service.set_monitoring(await service.get(camera_id, me), True)
    return SuccessResponse(
        data=await service.response(camera, with_owner=False), message="Monitoring started."
    )


@router.post("/{camera_id}/stop", response_model=SuccessResponse[CameraResponse])
async def stop_my_camera(
    camera_id: str, me: Me, service: Service
) -> SuccessResponse[CameraResponse]:
    camera = await service.set_monitoring(await service.get(camera_id, me), False)
    return SuccessResponse(
        data=await service.response(camera, with_owner=False), message="Monitoring stopped."
    )


@router.delete("/{camera_id}", response_model=MessageResponse)
async def unlink_my_camera(camera_id: str, me: Me, service: Service) -> MessageResponse:
    """Unlink a camera. Its incident history is kept."""
    await service.delete(await service.get(camera_id, me))
    return MessageResponse(message="Camera unlinked.")


# ====================================================================== admin: all cameras


@admin_router.get("/summary", response_model=SuccessResponse[CameraSummaryResponse])
async def camera_summary(
    _: Admin, service: Service, owner_id: Annotated[str | None, Query(alias="ownerId")] = None
) -> SuccessResponse[CameraSummaryResponse]:
    """Linked cameras across all users (or one owner), online state and incident counts."""
    return SuccessResponse(data=await service.summary(_oid(owner_id, "owner ID")))


@admin_router.post("/test", response_model=SuccessResponse[CameraTestResponse])
async def admin_test_camera(
    data: CameraTestRequest, _: Admin, service: Service
) -> SuccessResponse[CameraTestResponse]:
    return SuccessResponse(data=await service.test_stream(data.stream_url))


@admin_router.get("/incidents", response_model=SuccessResponse[PaginatedResponse[IncidentResponse]])
async def all_incidents(
    _: Admin,
    service: Service,
    pagination: Page,
    filters: IncidentQuery,
    owner_id: Annotated[str | None, Query(alias="ownerId")] = None,
) -> SuccessResponse[PaginatedResponse[IncidentResponse]]:
    owner = _oid(owner_id, "owner ID")
    query = {**filters, "owner_id": owner} if owner else filters
    return SuccessResponse(data=await service.list_incidents(query, pagination, admin=True))


@admin_router.get("/incidents/{incident_id}", response_model=SuccessResponse[IncidentResponse])
async def any_incident(
    incident_id: str, admin: Admin, service: Service
) -> SuccessResponse[IncidentResponse]:
    incident = await service.get_incident(incident_id, admin, admin=True)
    return SuccessResponse(data=await service.incident_response(incident, admin=True))


@admin_router.get("/incidents/{incident_id}/snapshot", response_class=Response, responses=JPEG)
async def any_incident_snapshot(incident_id: str, admin: Admin, service: Service) -> Response:
    image = await service.snapshot(incident_id, admin, admin=True)
    return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "private"})


@admin_router.patch("/incidents/{incident_id}", response_model=SuccessResponse[IncidentResponse])
async def update_any_incident(
    incident_id: str, data: IncidentUpdateRequest, admin: Admin, service: Service
) -> SuccessResponse[IncidentResponse]:
    incident = await service.get_incident(incident_id, admin, admin=True)
    updated = await service.update_incident(incident, data, admin)
    return SuccessResponse(data=await service.incident_response(updated, admin=True))


@admin_router.get("", response_model=SuccessResponse[PaginatedResponse[CameraResponse]])
async def all_cameras(
    _: Admin,
    service: Service,
    pagination: Page,
    search: Search = None,
    owner_id: Annotated[str | None, Query(alias="ownerId")] = None,
    monitoring: Annotated[bool | None, Query()] = None,
) -> SuccessResponse[PaginatedResponse[CameraResponse]]:
    filters: MongoDocument = {}
    if (owner := _oid(owner_id, "owner ID")) is not None:
        filters["owner_id"] = owner
    if monitoring is not None:
        filters["monitoring_enabled"] = monitoring
    return SuccessResponse(
        data=await service.list_cameras(filters, pagination, search=search, with_owner=True)
    )


@admin_router.post(
    "", response_model=SuccessResponse[CameraResponse], status_code=status.HTTP_201_CREATED
)
async def admin_link_camera(
    data: AdminCameraCreateRequest, admin: Admin, service: Service
) -> SuccessResponse[CameraResponse]:
    """Link a camera for any account (`ownerId`), or for the admin when omitted."""
    owner = await service.resolve_owner(data.owner_id, admin)
    camera = await service.create(owner, admin, data)
    return SuccessResponse(
        data=await service.response(camera, with_owner=True), message="Camera linked."
    )


@admin_router.get("/{camera_id}", response_model=SuccessResponse[CameraResponse])
async def any_camera(
    camera_id: str, admin: Admin, service: Service
) -> SuccessResponse[CameraResponse]:
    camera = await service.get(camera_id, admin, admin=True)
    return SuccessResponse(data=await service.response(camera, with_owner=True))


@admin_router.patch("/{camera_id}", response_model=SuccessResponse[CameraResponse])
async def update_any_camera(
    camera_id: str, data: CameraUpdateRequest, admin: Admin, service: Service
) -> SuccessResponse[CameraResponse]:
    camera = await service.update(await service.get(camera_id, admin, admin=True), data)
    return SuccessResponse(data=await service.response(camera, with_owner=True))


@admin_router.post("/{camera_id}/start", response_model=SuccessResponse[CameraResponse])
async def start_any_camera(
    camera_id: str, admin: Admin, service: Service
) -> SuccessResponse[CameraResponse]:
    camera = await service.set_monitoring(await service.get(camera_id, admin, admin=True), True)
    return SuccessResponse(
        data=await service.response(camera, with_owner=True), message="Monitoring started."
    )


@admin_router.post("/{camera_id}/stop", response_model=SuccessResponse[CameraResponse])
async def stop_any_camera(
    camera_id: str, admin: Admin, service: Service
) -> SuccessResponse[CameraResponse]:
    camera = await service.set_monitoring(await service.get(camera_id, admin, admin=True), False)
    return SuccessResponse(
        data=await service.response(camera, with_owner=True), message="Monitoring stopped."
    )


@admin_router.delete("/{camera_id}", response_model=MessageResponse)
async def unlink_any_camera(camera_id: str, admin: Admin, service: Service) -> MessageResponse:
    await service.delete(await service.get(camera_id, admin, admin=True))
    return MessageResponse(message="Camera unlinked.")
