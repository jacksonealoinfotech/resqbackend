"""Generic MongoDB repository and document-model base.

Repositories own all database access for one collection and return typed document models;
services never touch PyMongo directly. Repositories do not catch business rules: they translate
driver-level outcomes (e.g. duplicate keys) into domain exceptions where the caller needs them.
"""

from datetime import datetime
from typing import Any, ClassVar, Generic, TypeVar

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field
from pymongo import ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.common.utils import utc_now


class MongoDocumentModel(BaseModel):
    """Base for persisted documents. `id` maps to MongoDB `_id`."""

    model_config = ConfigDict(arbitrary_types_allowed=True, populate_by_name=True)

    id: ObjectId = Field(default_factory=ObjectId, alias="_id")

    def to_document(self) -> MongoDocument:
        """Serialize for insertion, keeping native BSON types (ObjectId, datetime)."""
        return self.model_dump(by_alias=True, mode="python")

    @property
    def id_str(self) -> str:
        return str(self.id)


class TimestampedDocumentModel(MongoDocumentModel):
    """Document with UTC creation and update timestamps."""

    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


DocT = TypeVar("DocT", bound=MongoDocumentModel)


class BaseRepository(Generic[DocT]):
    """Typed CRUD helpers shared by collection repositories."""

    collection_name: ClassVar[str]
    model: type[DocT]

    def __init__(self, db: AsyncDatabase[MongoDocument]) -> None:
        self.db = db
        self.collection: AsyncCollection[MongoDocument] = db[self.collection_name]

    def _to_model(self, document: MongoDocument | None) -> DocT | None:
        return self.model.model_validate(document) if document is not None else None

    async def get_by_id(self, document_id: ObjectId) -> DocT | None:
        return self._to_model(await self.collection.find_one({"_id": document_id}))

    async def find_one(self, filters: MongoDocument) -> DocT | None:
        return self._to_model(await self.collection.find_one(filters))

    async def insert(self, document: DocT) -> DocT:
        await self.collection.insert_one(document.to_document())
        return document

    async def find_page(
        self,
        filters: MongoDocument,
        *,
        skip: int,
        limit: int,
        sort: list[tuple[str, int]],
    ) -> tuple[list[DocT], int]:
        """Return one page of matching documents plus the total match count."""
        cursor = self.collection.find(filters).sort(sort).skip(skip).limit(limit)
        documents = await cursor.to_list(length=limit)
        total = await self.collection.count_documents(filters)
        return [self.model.model_validate(doc) for doc in documents], total

    async def update_fields(
        self,
        document_id: ObjectId,
        fields: dict[str, Any],
        *,
        extra_filter: MongoDocument | None = None,
    ) -> DocT | None:
        """Atomically `$set` fields (plus `updated_at`) and return the updated document.

        `extra_filter` makes the update conditional (compare-and-set). Returns None when no
        document matched, which callers use to detect invalid state transitions.
        """
        query: MongoDocument = {"_id": document_id, **(extra_filter or {})}
        updated = await self.collection.find_one_and_update(
            query,
            {"$set": {**fields, "updated_at": utc_now()}},
            return_document=ReturnDocument.AFTER,
        )
        return self._to_model(updated)
