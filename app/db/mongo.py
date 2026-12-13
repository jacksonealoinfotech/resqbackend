"""MongoDB client lifecycle (PyMongo Async) and the request-scoped database dependency."""

from datetime import UTC

from pymongo import AsyncMongoClient
from pymongo.asynchronous.database import AsyncDatabase

from app.common.types import MongoDocument
from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger("mongodb")

_client: AsyncMongoClient[MongoDocument] | None = None


def create_client(uri: str | None = None) -> AsyncMongoClient[MongoDocument]:
    """Build a client with platform-wide options. Datetimes are returned timezone-aware in UTC."""
    settings = get_settings()
    return AsyncMongoClient(
        uri or settings.MONGODB_URI,
        tz_aware=True,
        tzinfo=UTC,
        uuidRepresentation="standard",
        serverSelectionTimeoutMS=settings.MONGODB_SERVER_SELECTION_TIMEOUT_MS,
        maxPoolSize=settings.MONGODB_MAX_POOL_SIZE,
        appname=settings.APP_NAME,
    )


def get_client() -> AsyncMongoClient[MongoDocument]:
    """Return the process-wide client, creating it lazily (connections open on first use)."""
    global _client
    if _client is None:
        _client = create_client()
        logger.info("mongodb_client_initialized", database=get_settings().MONGODB_DB_NAME)
    return _client


def get_database() -> AsyncDatabase[MongoDocument]:
    """Return the configured application database."""
    return get_client()[get_settings().MONGODB_DB_NAME]


async def get_db() -> AsyncDatabase[MongoDocument]:
    """FastAPI dependency providing the application database (overridden in tests)."""
    return get_database()


async def check_database_health(db: AsyncDatabase[MongoDocument] | None = None) -> bool:
    """Run a lightweight `ping` against MongoDB."""
    try:
        target = db if db is not None else get_database()
        await target.command("ping")
        return True
    except Exception as err:
        logger.error("database_health_check_failed", error=type(err).__name__)
        return False


async def close_client() -> None:
    """Close the client during application shutdown."""
    global _client
    if _client is not None:
        logger.info("closing_mongodb_client")
        await _client.close()
        _client = None
