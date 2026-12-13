"""Shared type definitions and aliases."""

from typing import Any, TypeVar

from pydantic import BaseModel

ModelType = TypeVar("ModelType")
CreateSchemaType = TypeVar("CreateSchemaType", bound=BaseModel)
UpdateSchemaType = TypeVar("UpdateSchemaType", bound=BaseModel)
ResponseSchemaType = TypeVar("ResponseSchemaType", bound=BaseModel)

JSONDict = dict[str, Any]
# Raw MongoDB document as returned by PyMongo.
MongoDocument = dict[str, Any]
