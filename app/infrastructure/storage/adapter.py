"""File upload and object storage abstraction."""

import asyncio
import io
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

from app.core.config import get_settings
from app.core.exceptions import BadRequestError, ExternalServiceError
from app.core.logging import get_logger

logger = get_logger("storage_adapter")


@dataclass(frozen=True)
class StoredFile:
    key: str
    url: str


class StorageAdapter(Protocol):
    """Protocol for secure object storage providers."""

    async def save_file(self, filename: str, content: bytes, content_type: str) -> StoredFile: ...

    async def delete_file(self, file_key: str) -> bool: ...


class LocalStorageAdapter:
    """Local filesystem storage adapter enforcing path-traversal safeguards and randomized naming."""

    def __init__(self, base_directory: str = "uploads") -> None:
        self.base_dir = Path(base_directory).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_safe_path(self, file_key: str) -> Path:
        target = (self.base_dir / file_key).resolve()
        if not str(target).startswith(str(self.base_dir)):
            raise BadRequestError("Invalid file path: path traversal detected.")
        return target

    async def save_file(self, filename: str, content: bytes, content_type: str) -> StoredFile:
        # Sanitize extension and generate randomized unique identifier
        ext = os.path.splitext(filename)[1].lower()
        if len(ext) > 10 or "/" in ext or "\\" in ext:
            ext = ""
        secure_key = f"{uuid.uuid4().hex}{ext}"
        target_path = self._resolve_safe_path(secure_key)

        target_path.write_bytes(content)
        logger.info(
            "file_stored_successfully",
            file_key=secure_key,
            size_bytes=len(content),
            content_type=content_type,
        )
        return StoredFile(secure_key, self.file_url(secure_key))

    async def delete_file(self, file_key: str) -> bool:
        target_path = self._resolve_safe_path(file_key)
        if target_path.exists() and target_path.is_file():
            target_path.unlink()
            return True
        return False

    def file_url(self, file_key: str) -> str:
        return f"/uploads/{quote(file_key)}"


class CloudinaryStorageAdapter:
    """Cloudinary video storage with Cloudinary public IDs as stable object keys."""

    def __init__(self) -> None:
        settings = get_settings()
        credentials = (
            settings.CLOUDINARY_CLOUD_NAME,
            settings.CLOUDINARY_API_KEY,
            settings.CLOUDINARY_API_SECRET,
        )
        if not all(credentials):
            raise ExternalServiceError(
                "Cloudinary",
                "Set CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET.",
            )
        try:
            import cloudinary

            cloudinary.config(
                cloud_name=settings.CLOUDINARY_CLOUD_NAME,
                api_key=settings.CLOUDINARY_API_KEY,
                api_secret=settings.CLOUDINARY_API_SECRET,
                secure=True,
            )
        except Exception as err:
            raise ExternalServiceError("Cloudinary", "Could not initialize video storage.") from err

    async def save_file(self, filename: str, content: bytes, content_type: str) -> StoredFile:
        try:
            import cloudinary.uploader

            stream = io.BytesIO(content)
            stream.name = filename or f"{uuid.uuid4().hex}.mp4"
            result = await asyncio.to_thread(
                cloudinary.uploader.upload_large,
                stream,
                resource_type="video",
                folder="saferoad/videos",
                use_filename=False,
                unique_filename=True,
                chunk_size=6_000_000,
            )
            return StoredFile(key=result["public_id"], url=result["secure_url"])
        except Exception as err:
            raise ExternalServiceError("Cloudinary", "Could not upload video.") from err

    async def delete_file(self, file_key: str) -> bool:
        try:
            import cloudinary.uploader

            result = await asyncio.to_thread(
                cloudinary.uploader.destroy, file_key, resource_type="video", invalidate=True
            )
            return result.get("result") in {"ok", "not found"}
        except Exception as err:
            raise ExternalServiceError("Cloudinary", "Could not delete video.") from err


def get_storage_adapter() -> StorageAdapter:
    """Provide configured storage adapter instance."""
    settings = get_settings()
    return (
        CloudinaryStorageAdapter()
        if settings.STORAGE_BACKEND == "cloudinary"
        else LocalStorageAdapter()
    )
