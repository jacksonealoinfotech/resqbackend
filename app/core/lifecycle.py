"""Application lifespan manager for graceful resource initialization and teardown."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.core.observability import setup_telemetry
from app.db.indexes import ensure_indexes
from app.db.mongo import check_database_health, close_client, get_database
from app.infrastructure.http.client import close_http_client, get_http_client
from app.infrastructure.realtime.hub import hub as realtime_hub
from app.infrastructure.redis.client import close_redis_client, get_redis_client
from app.modules.cameras.supervisor import start_camera_supervisor, stop_camera_supervisor
from app.modules.detection.model import load_accident_model

logger = get_logger("lifecycle")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Execute startup and shutdown procedures cleanly."""
    settings = get_settings()

    # --- STARTUP ---
    configure_logging(log_level=settings.LOG_LEVEL, log_format=settings.LOG_FORMAT)
    logger.info(
        "application_starting",
        app_name=settings.APP_NAME,
        env=settings.APP_ENV,
        debug=settings.APP_DEBUG,
    )

    setup_telemetry()

    # Connect to MongoDB and make sure every declared index exists (idempotent).
    db = get_database()
    if await check_database_health(db):
        await ensure_indexes(db)
    else:
        # Start anyway so liveness works; readiness reports the failure. Indexes are created on
        # the next start, so do not serve production traffic while readiness is failing.
        logger.error("database_unreachable_at_startup_indexes_not_ensured")

    # Initialize Redis if enabled
    if settings.REDIS_ENABLED:
        get_redis_client()

    # Warm up shared HTTP client
    get_http_client()

    # Real-time admin feed (subscribes to Redis when enabled, so all workers share events)
    await realtime_hub.start()

    # Load the accident-detection model once per process. A missing or invalid model does not
    # stop the API; detection endpoints answer 503 until valid weights are installed.
    if not settings.APP_ENV.is_testing:
        await asyncio.to_thread(load_accident_model, settings)
        # Live camera monitoring (only the process holding the lease runs monitors).
        start_camera_supervisor(db)

    logger.info("application_startup_completed")
    yield

    # --- SHUTDOWN ---
    logger.info("application_shutdown_initiated")
    await stop_camera_supervisor()
    await realtime_hub.stop()
    await close_http_client()
    await close_redis_client()
    await close_client()
    logger.info("application_shutdown_completed")
