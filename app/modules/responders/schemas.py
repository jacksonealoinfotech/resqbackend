"""Schemas for administrator review of emergency responder applications."""

from datetime import datetime

from pydantic import Field

from app.common.schemas import RequestSchema
from app.modules.users.models import UserDocument
from app.modules.users.schemas import UserProfileResponse


class ResponderApplicationResponse(UserProfileResponse):
    """Responder account with review metadata (admin view only)."""

    approved_at: datetime | None = None
    approved_by: str | None = None
    rejected_at: datetime | None = None
    rejected_by: str | None = None
    rejection_reason: str | None = None
    review_note: str | None = None

    @classmethod
    def from_document(cls, user: UserDocument) -> "ResponderApplicationResponse":
        profile = UserProfileResponse.from_document(user).model_dump()
        return cls.model_validate(
            {
                **profile,
                "approved_at": user.approved_at,
                "approved_by": str(user.approved_by) if user.approved_by else None,
                "rejected_at": user.rejected_at,
                "rejected_by": str(user.rejected_by) if user.rejected_by else None,
                "rejection_reason": user.rejection_reason,
                "review_note": user.review_note,
            }
        )


class ApproveResponderRequest(RequestSchema):
    note: str | None = Field(default=None, max_length=500, description="Optional internal note")


class RejectResponderRequest(RequestSchema):
    reason: str = Field(min_length=3, max_length=500, description="Reason for rejection")
