"""Video metadata and object storage orchestration."""

from datetime import datetime

from bson import ObjectId

from app.common.utils import utc_now
from app.common.validators import parse_object_id
from app.core.exceptions import PermissionDeniedError, ResourceNotFoundError
from app.core.pagination import PaginatedResponse, PaginationParams
from app.infrastructure.storage.adapter import StorageAdapter, get_storage_adapter
from app.modules.users.models import UserDocument
from app.modules.videos.models import VideoDocument
from app.modules.videos.repository import VideoRepository
from app.modules.videos.schemas import VideoOwnerOption, VideoResponse


class VideoService:
    def __init__(self, videos: VideoRepository, storage: StorageAdapter | None = None) -> None:
        self.videos = videos
        self.storage = storage

    def _get_storage(self) -> StorageAdapter:
        if self.storage is None:
            self.storage = get_storage_adapter()
        return self.storage

    async def create(
        self,
        owner: UserDocument,
        *,
        filename: str,
        content_type: str,
        content: bytes,
        description: str | None,
    ) -> VideoDocument:
        storage = self._get_storage()
        stored_file = await storage.save_file(filename, content, content_type)
        video = VideoDocument(
            owner_id=owner.id,
            filename=filename,
            content_type=content_type,
            size_bytes=len(content),
            storage_key=stored_file.key,
            url=stored_file.url,
            description=description.strip() if description and description.strip() else None,
            uploaded_at=utc_now(),
        )
        try:
            return await self.videos.insert(video)
        except Exception:
            await storage.delete_file(stored_file.key)
            raise

    async def list_mine(
        self,
        owner_id: ObjectId,
        pagination: PaginationParams,
        *,
        from_date: datetime | None,
        to_date: datetime | None,
        sort_order: str,
    ) -> PaginatedResponse[VideoResponse]:
        items, total = await self.videos.list_for_owner(
            owner_id,
            skip=pagination.offset,
            limit=pagination.limit,
            from_date=from_date,
            to_date=to_date,
            sort_order=sort_order,
        )
        return PaginatedResponse.create(
            [VideoResponse.from_document(item) for item in items], total, pagination
        )

    async def list_all(
        self,
        pagination: PaginationParams,
        *,
        owner_ids: list[ObjectId] | None,
        from_date: datetime | None,
        to_date: datetime | None,
        sort_order: str,
    ) -> PaginatedResponse[VideoResponse]:
        items, total = await self.videos.list_all(
            skip=pagination.offset,
            limit=pagination.limit,
            owner_ids=owner_ids,
            from_date=from_date,
            to_date=to_date,
            sort_order=sort_order,
        )
        return PaginatedResponse.create(
            [VideoResponse.from_document(item) for item in items], total, pagination
        )

    async def list_video_owners(
        self, pagination: PaginationParams, search: str | None
    ) -> PaginatedResponse[VideoOwnerOption]:
        items, total = await self.videos.list_video_owners(
            skip=pagination.offset, limit=pagination.limit, search=search
        )
        return PaginatedResponse.create(
            [VideoOwnerOption.model_validate(item) for item in items], total, pagination
        )

    async def get(self, video_id: str, user: UserDocument, *, admin: bool = False) -> VideoDocument:
        object_id = parse_object_id(video_id)
        video = await self.videos.get_by_id(object_id) if object_id else None
        if video is None:
            raise ResourceNotFoundError(resource="Video", identifier=video_id)
        if not admin and video.owner_id != user.id:
            raise PermissionDeniedError("You do not have access to this video.")
        return video

    async def delete(self, video: VideoDocument) -> None:
        await self._get_storage().delete_file(video.storage_key)
        await self.videos.collection.delete_one({"_id": video.id})
