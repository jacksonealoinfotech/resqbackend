"""Data access for refresh tokens."""

from bson import ObjectId
from pymongo import ASCENDING, IndexModel, ReturnDocument

from app.common.utils import utc_now
from app.modules.auth.models import RefreshTokenDocument, RevocationReason
from app.repositories.base import BaseRepository

REFRESH_TOKENS_COLLECTION = "refresh_tokens"

REFRESH_TOKEN_INDEXES = [
    IndexModel([("token_hash", ASCENDING)], unique=True, name="uq_refresh_tokens_hash"),
    IndexModel([("family_id", ASCENDING)], name="ix_refresh_tokens_family"),
    IndexModel([("user_id", ASCENDING)], name="ix_refresh_tokens_user"),
    # TTL: MongoDB deletes token records automatically once they expire.
    IndexModel([("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_refresh_tokens"),
]


class AuthRepository(BaseRepository[RefreshTokenDocument]):
    """Persistence and revocation of refresh tokens."""

    collection_name = REFRESH_TOKENS_COLLECTION
    model = RefreshTokenDocument

    async def get_by_hash(self, token_hash: str) -> RefreshTokenDocument | None:
        return await self.find_one({"token_hash": token_hash})

    async def consume(self, token_hash: str) -> RefreshTokenDocument | None:
        """Atomically revoke a currently-valid token for rotation.

        Returns None if the token was already revoked, so two concurrent refreshes with the same
        token cannot both succeed (the loser is treated as token reuse).
        """
        document = await self.collection.find_one_and_update(
            {"token_hash": token_hash, "is_revoked": False},
            {"$set": _revoked(RevocationReason.ROTATED)},
            return_document=ReturnDocument.BEFORE,
        )
        return self._to_model(document)

    async def revoke_family(self, family_id: str) -> int:
        result = await self.collection.update_many(
            {"family_id": family_id, "is_revoked": False},
            {"$set": _revoked(RevocationReason.SESSION_REVOKED)},
        )
        return result.modified_count

    async def revoke_user_tokens(self, user_id: ObjectId) -> int:
        result = await self.collection.update_many(
            {"user_id": user_id, "is_revoked": False},
            {"$set": _revoked(RevocationReason.ALL_SESSIONS_REVOKED)},
        )
        return result.modified_count


def _revoked(reason: RevocationReason) -> dict[str, object]:
    return {"is_revoked": True, "revoked_at": utc_now(), "revocation_reason": reason.value}
