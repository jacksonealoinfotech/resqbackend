"""User module dependency providers."""

from fastapi import Depends
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.db.mongo import get_db
from app.modules.audit.dependencies import get_audit_service
from app.modules.audit.service import AuditService
from app.modules.users.repository import UserRepository
from app.modules.users.service import UserService


def get_user_repository(db: AsyncDatabase[MongoDocument] = Depends(get_db)) -> UserRepository:
    return UserRepository(db)


def get_user_service(
    repository: UserRepository = Depends(get_user_repository),
    audit: AuditService = Depends(get_audit_service),
) -> UserService:
    return UserService(repository, audit)
