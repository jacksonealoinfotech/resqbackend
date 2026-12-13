"""Data access for the `users` collection."""

import re
from typing import Any

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel
from pymongo.errors import DuplicateKeyError

from app.common.enums import ApprovalStatus, UserRole
from app.common.types import MongoDocument
from app.common.utils import utc_now
from app.common.validators import normalize_email
from app.modules.users.exceptions import EmailAlreadyRegisteredError
from app.modules.users.models import UserDocument
from app.repositories.base import BaseRepository

USERS_COLLECTION = "users"

USER_INDEXES = [
    # Emails are normalized before storage, so a plain unique index enforces case-insensitive
    # uniqueness. This index (not a prior lookup) is the authority against duplicate sign-ups.
    IndexModel([("email", ASCENDING)], unique=True, name="uq_users_email"),
    IndexModel([("phone", ASCENDING)], name="ix_users_phone"),
    IndexModel([("role", ASCENDING)], name="ix_users_role"),
    IndexModel([("account_status", ASCENDING)], name="ix_users_account_status"),
    IndexModel([("approval_status", ASCENDING)], name="ix_users_approval_status"),
    # Admin review queue: responders filtered by approval status, newest first.
    IndexModel(
        [("role", ASCENDING), ("approval_status", ASCENDING), ("created_at", DESCENDING)],
        name="ix_users_role_approval_created",
    ),
]


class UserRepository(BaseRepository[UserDocument]):
    """Data access repository for user documents."""

    collection_name = USERS_COLLECTION
    model = UserDocument

    async def create(self, user: UserDocument) -> UserDocument:
        """Insert a new user. Raises EmailAlreadyRegisteredError on a duplicate email."""
        try:
            return await self.insert(user)
        except DuplicateKeyError:
            raise EmailAlreadyRegisteredError() from None

    async def get_by_email(self, email: str) -> UserDocument | None:
        return await self.find_one({"email": normalize_email(email)})

    async def exists_with_role(self, role: UserRole) -> bool:
        return await self.collection.count_documents({"role": role.value}, limit=1) > 0

    async def record_login(self, user_id: ObjectId) -> None:
        await self.collection.update_one({"_id": user_id}, {"$set": {"last_login_at": utc_now()}})

    async def update_password_hash(self, user_id: ObjectId, password_hash: str) -> None:
        now = utc_now()
        await self.collection.update_one(
            {"_id": user_id},
            {
                "$set": {
                    "password_hash": password_hash,
                    "password_changed_at": now,
                    "updated_at": now,
                }
            },
        )

    async def list_responders(
        self,
        *,
        approval_status: ApprovalStatus | None,
        search: str | None,
        skip: int,
        limit: int,
    ) -> tuple[list[UserDocument], int]:
        """Page through emergency responder accounts, newest first."""
        filters: MongoDocument = {"role": UserRole.EMERGENCY_RESPONDER.value}
        if approval_status is not None:
            filters["approval_status"] = approval_status.value
        if search:
            # Escape user input: never let it be interpreted as a regular expression.
            pattern = {"$regex": re.escape(search.strip()), "$options": "i"}
            filters["$or"] = [
                {"full_name": pattern},
                {"email": pattern},
                {"organization_name": pattern},
            ]
        return await self.find_page(
            filters, skip=skip, limit=limit, sort=[("created_at", DESCENDING), ("_id", DESCENDING)]
        )

    async def transition_responder_approval(
        self,
        user_id: ObjectId,
        *,
        expected: ApprovalStatus,
        target: ApprovalStatus,
        fields: dict[str, Any],
    ) -> UserDocument | None:
        """Compare-and-set the approval status of a responder in one atomic operation.

        Returns None if the document is not a responder in the `expected` state, so concurrent
        or repeated reviews can never both succeed.
        """
        return await self.update_fields(
            user_id,
            {"approval_status": target.value, **fields},
            extra_filter={
                "role": UserRole.EMERGENCY_RESPONDER.value,
                "approval_status": expected.value,
            },
        )
