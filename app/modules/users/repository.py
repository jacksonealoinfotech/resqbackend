"""Data access for the `users` collection."""

import re
from datetime import timedelta
from typing import Any

from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel
from pymongo.errors import DuplicateKeyError

from app.common.enums import AccountStatus, ApprovalStatus, UserRole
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

    # ------------------------------------------------------------------ admin user management

    async def list_users(
        self,
        *,
        role: UserRole | None,
        account_status: AccountStatus | None,
        approval_status: ApprovalStatus | None,
        search: str | None,
        sort: str,
        skip: int,
        limit: int,
    ) -> tuple[list[UserDocument], int]:
        filters: MongoDocument = {}
        if role is not None:
            filters["role"] = role.value
        if account_status is not None:
            filters["account_status"] = account_status.value
        if approval_status is not None:
            filters["approval_status"] = approval_status.value
        if search and search.strip():
            # Escape user input: never let it be interpreted as a regular expression.
            pattern = {"$regex": re.escape(search.strip()), "$options": "i"}
            filters["$or"] = [{"full_name": pattern}, {"email": pattern}, {"phone": pattern}]
        order: list[tuple[str, int]] = {
            "newest": [("created_at", DESCENDING), ("_id", DESCENDING)],
            "oldest": [("created_at", ASCENDING), ("_id", ASCENDING)],
            "name": [("full_name", ASCENDING), ("_id", ASCENDING)],
            "last_login": [("last_login_at", DESCENDING), ("_id", DESCENDING)],
        }[sort]
        return await self.find_page(filters, skip=skip, limit=limit, sort=order)

    async def update_profile_fields(
        self, user_id: ObjectId, fields: dict[str, Any]
    ) -> UserDocument | None:
        """Update profile fields; a duplicate email raises EmailAlreadyRegisteredError."""
        try:
            return await self.update_fields(user_id, fields)
        except DuplicateKeyError:
            raise EmailAlreadyRegisteredError() from None

    async def set_account_status(
        self,
        user_id: ObjectId,
        *,
        target: AccountStatus,
        unless: AccountStatus,
        fields: dict[str, Any],
    ) -> UserDocument | None:
        """Compare-and-set the account status. None if the account is already in `unless`."""
        return await self.update_fields(
            user_id,
            {"account_status": target.value, **fields},
            extra_filter={"account_status": {"$ne": unless.value}},
        )

    async def stats(self) -> dict[str, int]:
        def count_if(field: str, value: str) -> MongoDocument:
            return {"$sum": {"$cond": [{"$eq": [f"${field}", value]}, 1, 0]}}

        week_ago = utc_now() - timedelta(days=7)
        cursor = await self.collection.aggregate(
            [
                {
                    "$group": {
                        "_id": None,
                        "total": {"$sum": 1},
                        "admins": count_if("role", UserRole.ADMIN.value),
                        "users": count_if("role", UserRole.USER.value),
                        "responders": count_if("role", UserRole.EMERGENCY_RESPONDER.value),
                        "active": count_if("account_status", AccountStatus.ACTIVE.value),
                        "inactive": count_if("account_status", AccountStatus.INACTIVE.value),
                        "blocked": count_if("account_status", AccountStatus.SUSPENDED.value),
                        "pending_responders": {
                            "$sum": {
                                "$cond": [
                                    {
                                        "$and": [
                                            {
                                                "$eq": [
                                                    "$role",
                                                    UserRole.EMERGENCY_RESPONDER.value,
                                                ]
                                            },
                                            {
                                                "$eq": [
                                                    "$approval_status",
                                                    ApprovalStatus.PENDING.value,
                                                ]
                                            },
                                        ]
                                    },
                                    1,
                                    0,
                                ]
                            }
                        },
                        "new_last_7_days": {
                            "$sum": {"$cond": [{"$gte": ["$created_at", week_ago]}, 1, 0]}
                        },
                    }
                }
            ]
        )
        rows = await cursor.to_list(length=1)
        return rows[0] if rows else {}
