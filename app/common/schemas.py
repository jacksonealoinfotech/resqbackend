"""Shared Pydantic schema primitives.

API JSON uses camelCase (the frontend contract); Python code uses snake_case. `BaseSchema`
bridges the two with an alias generator, and FastAPI serializes response models by alias.
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class BaseSchema(BaseModel):
    """Base schema for API payloads: camelCase on the wire, snake_case in Python."""

    model_config = ConfigDict(
        from_attributes=True,
        populate_by_name=True,
        str_strip_whitespace=True,
        alias_generator=to_camel,
    )


class RequestSchema(BaseSchema):
    """Base for request bodies. Unknown fields are rejected (422) so that privileged attributes
    such as `role` or `approvalStatus` can never be smuggled into a request."""

    model_config = ConfigDict(extra="forbid")


class IDSchema(BaseSchema):
    """Schema mixin exposing a MongoDB ObjectId as an opaque string identifier."""

    id: str = Field(description="Unique record identifier")


class TimestampSchema(BaseSchema):
    """Schema mixin providing creation and modification UTC timestamps."""

    created_at: datetime = Field(description="Record creation UTC timestamp")
    updated_at: datetime = Field(description="Record last modification UTC timestamp")
