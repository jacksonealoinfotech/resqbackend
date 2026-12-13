"""Audit dependency providers."""

from fastapi import Depends, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.db.mongo import get_db
from app.modules.audit.repository import AuditLogRepository
from app.modules.audit.service import AuditService, RequestContext


def get_audit_service(db: AsyncDatabase[MongoDocument] = Depends(get_db)) -> AuditService:
    return AuditService(AuditLogRepository(db))


def get_request_context(request: Request) -> RequestContext:
    return RequestContext.from_request(request)
