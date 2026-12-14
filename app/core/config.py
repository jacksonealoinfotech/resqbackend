"""Centralized typed application settings using Pydantic Settings."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.constants import Environment


class Settings(BaseSettings):
    """Production application settings with strict validation and environment separation."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Application Metadata ---
    APP_NAME: str = Field(default="SafeRoad AI", description="Application name")
    APP_ENV: Environment = Field(
        default=Environment.DEVELOPMENT, description="Application execution environment"
    )
    APP_DEBUG: bool = Field(default=False, description="Debug mode flag")
    APP_HOST: str = Field(default="0.0.0.0", description="Bind host")
    APP_PORT: int = Field(default=8000, description="Bind port")
    API_V1_PREFIX: str = Field(default="/api/v1", description="API v1 route prefix")
    SECRET_KEY: str = Field(
        default="development-insecure-secret-key-32-chars-minimum-length-for-testing",
        min_length=32,
        description="Core encryption secret key",
    )

    # --- Security & CORS ---
    # Explicit origins only: credentialed (cookie) requests must never use a wildcard origin.
    ALLOWED_CORS_ORIGINS: list[str] | str = Field(
        default=[
            "http://localhost:5173",  # resQroad-admin (Vite dev)
            "http://127.0.0.1:5173",
            "http://localhost:5174",  # resQroad-user (Vite dev)
            "http://127.0.0.1:5174",
        ],
        description="Allowed CORS origin domains",
    )
    ALLOWED_HOSTS: list[str] | str = Field(default=["*"], description="Allowed host headers")

    # --- MongoDB Settings ---
    MONGODB_URI: str = Field(
        default="mongodb://localhost:27017",
        description="MongoDB connection string (Atlas: mongodb+srv://...). Keep it out of source control.",
    )
    MONGODB_DB_NAME: str = Field(default="saferoad_db", min_length=1, max_length=63)
    MONGODB_SERVER_SELECTION_TIMEOUT_MS: int = Field(default=5000, ge=100, le=60000)
    MONGODB_MAX_POOL_SIZE: int = Field(default=50, ge=1, le=500)

    # --- Video object storage ---
    STORAGE_BACKEND: Literal["cloudinary", "local"] = Field(default="cloudinary")
    CLOUDINARY_CLOUD_NAME: str = Field(default="")
    CLOUDINARY_API_KEY: str = Field(default="")
    CLOUDINARY_API_SECRET: str = Field(default="")
    VIDEO_MAX_UPLOAD_BYTES: int = Field(default=209_715_200, ge=1)

    # --- AI accident detection ---
    # Weights must come from a model trained on an accident dataset (see docs/modules/detection.md).
    # A generic COCO checkpoint such as yolov8n.pt has no accident class and is refused at load.
    ACCIDENT_MODEL_PATH: str = Field(default="models/accident_yolo.pt")
    # Comma-separated class names (as stored in the weights) that mean "accident".
    ACCIDENT_CLASS_NAMES: str = Field(default="accident")
    # Class name(s) that mean "no accident". An accident box overlapping a more confident box of
    # one of these classes is discarded (counter-evidence). Empty = disabled.
    NON_ACCIDENT_CLASS_NAMES: str = Field(default="non accident")
    ACCIDENT_CONF_THRESHOLD: float = Field(default=0.7, gt=0.0, le=1.0)
    # A sampled frame is analysed this many times per second of video (frame sampling).
    DETECTION_SAMPLE_FPS: float = Field(default=5.0, gt=0.0, le=60.0)
    # Positive frames closer than this are merged into one accident event.
    DETECTION_EVENT_GAP_SECONDS: float = Field(default=1.0, ge=0.0, le=30.0)
    # An event needs at least this many positive sampled frames (suppresses one-frame flickers).
    DETECTION_MIN_HITS: int = Field(default=5, ge=1, le=100)
    DETECTION_IMAGE_SIZE: int = Field(default=640, ge=160, le=1920)
    # "" = auto, otherwise "cpu", "mps" (Apple Silicon) or a CUDA index such as "0".
    DETECTION_DEVICE: str = Field(default="")
    DETECTION_SAVE_ANNOTATED: bool = Field(default=False)
    DETECTION_MAX_CONCURRENT_JOBS: int = Field(default=1, ge=1, le=8)
    # A pending/processing job older than this is treated as abandoned and may be restarted.
    DETECTION_JOB_TIMEOUT_SECONDS: int = Field(default=3600, ge=60)
    # Location recorded for detected accidents until videos carry real GPS data (default: Chennai).
    DEFAULT_ACCIDENT_LATITUDE: float = Field(default=13.0827, ge=-90, le=90)
    DEFAULT_ACCIDENT_LONGITUDE: float = Field(default=80.2707, ge=-180, le=180)
    DEFAULT_ACCIDENT_LOCATION_NAME: str = Field(default="Chennai, Tamil Nadu, India")

    # --- Live camera monitoring ---
    # Process-level switch: false = this deployment never reads camera streams.
    CAMERA_MONITORING_ENABLED: bool = Field(default=True)
    CAMERA_SAMPLE_FPS: float = Field(default=2.0, gt=0.0, le=15.0)
    # An accident is confirmed when CAMERA_MIN_HITS positive frames fall in CAMERA_WINDOW_SECONDS.
    CAMERA_WINDOW_SECONDS: float = Field(default=3.0, gt=0.0, le=60.0)
    CAMERA_MIN_HITS: int = Field(default=4, ge=1, le=100)
    # No new incident from the same camera for this long after one is raised.
    CAMERA_ALERT_COOLDOWN_SECONDS: int = Field(default=120, ge=0, le=86400)
    CAMERA_MAX_MONITORED: int = Field(default=8, ge=1, le=64)
    CAMERA_OPEN_TIMEOUT_SECONDS: int = Field(default=10, ge=1, le=120)
    CAMERA_RECONNECT_MAX_SECONDS: int = Field(default=60, ge=1, le=3600)
    # Development/demo only: allow a local video file path as a camera (looped).
    CAMERA_ALLOW_FILE_SOURCES: bool = Field(default=False)

    @property
    def accident_class_names(self) -> set[str]:
        return {n.strip().lower() for n in self.ACCIDENT_CLASS_NAMES.split(",") if n.strip()}

    @property
    def non_accident_class_names(self) -> set[str]:
        return {n.strip().lower() for n in self.NON_ACCIDENT_CLASS_NAMES.split(",") if n.strip()}

    # --- Redis Settings ---
    REDIS_ENABLED: bool = Field(default=False)
    REDIS_URL: str = Field(default="redis://localhost:6379/0")
    REDIS_MAX_CONNECTIONS: int = Field(default=20, ge=1)
    REDIS_DEFAULT_TTL: int = Field(default=300, ge=1)

    # --- Authentication & JWT ---
    JWT_ALGORITHM: str = Field(default="HS256")
    JWT_SECRET_KEY: str = Field(
        default="development-insecure-jwt-secret-key-minimum-32-characters-needed",
        min_length=32,
    )
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=15, ge=1, le=1440)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=7, ge=1, le=90)
    JWT_ISSUER: str = Field(default="saferoad-api")
    JWT_AUDIENCE: str = Field(default="saferoad-web")

    # --- Refresh-token cookie ---
    # The refresh token lives only in an HttpOnly cookie scoped to the auth routes. The cookie
    # name is suffixed with the client portal ("_admin" / "_user") so the two web apps keep
    # independent sessions against the same API.
    REFRESH_COOKIE_NAME: str = Field(default="saferoad_refresh")
    REFRESH_COOKIE_SECURE: bool = Field(
        default=False, description="Must be true in production (HTTPS only)."
    )
    REFRESH_COOKIE_SAMESITE: Literal["lax", "strict", "none"] = Field(default="lax")
    REFRESH_COOKIE_DOMAIN: str | None = Field(default=None)
    # Client portal header ("admin" | "user"), required on login, refresh and logout. It selects
    # the portal's refresh cookie and doubles as CSRF protection: browsers cannot send a custom
    # header cross-site without a CORS preflight, which the origin allow-list rejects.
    CLIENT_HEADER_NAME: str = Field(default="X-SafeRoad-Client")

    # --- Rate Limiting ---
    RATE_LIMIT_ENABLED: bool = Field(default=True)
    RATE_LIMIT_DEFAULT_REQUESTS: int = Field(default=100, ge=1)
    RATE_LIMIT_DEFAULT_WINDOW_SECONDS: int = Field(default=60, ge=1)
    RATE_LIMIT_AUTH_REQUESTS: int = Field(default=10, ge=1)
    RATE_LIMIT_AUTH_WINDOW_SECONDS: int = Field(default=60, ge=1)

    # --- Idempotency ---
    IDEMPOTENCY_EXPIRE_SECONDS: int = Field(default=86400, ge=60)

    # --- Logging & Observability ---
    LOG_LEVEL: str = Field(default="INFO")
    LOG_FORMAT: str = Field(default="console")

    # --- External services ---
    EMAIL_BACKEND: str = Field(default="console")

    @field_validator("ALLOWED_CORS_ORIGINS", "ALLOWED_HOSTS", mode="before")
    @classmethod
    def assemble_string_list(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            if not v.strip():
                return []
            return [i.strip() for i in v.split(",") if i.strip()]
        return v

    @field_validator("JWT_ALGORITHM")
    @classmethod
    def validate_jwt_algorithm(cls, v: str) -> str:
        allowed = {"HS256", "HS384", "HS512", "RS256", "RS384", "RS512"}
        if v not in allowed:
            raise ValueError(f"Unsupported JWT algorithm '{v}'. Must be one of {allowed}")
        return v

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """Fail fast if insecure defaults are detected in production."""
        if self.APP_ENV.is_production:
            if "insecure" in self.SECRET_KEY.lower() or "development" in self.SECRET_KEY.lower():
                raise ValueError("SECRET_KEY must be a cryptographically secure key in production.")
            if (
                "insecure" in self.JWT_SECRET_KEY.lower()
                or "development" in self.JWT_SECRET_KEY.lower()
            ):
                raise ValueError(
                    "JWT_SECRET_KEY must be a cryptographically secure key in production."
                )
            if self.APP_DEBUG:
                raise ValueError("APP_DEBUG must be False in production.")
            if "*" in self.ALLOWED_CORS_ORIGINS:
                raise ValueError("Wildcard CORS origins are prohibited in production.")
            if "*" in self.ALLOWED_HOSTS:
                raise ValueError("Wildcard ALLOWED_HOSTS are prohibited in production.")
            if not self.REFRESH_COOKIE_SECURE:
                raise ValueError("REFRESH_COOKIE_SECURE must be true in production.")
            if self.CAMERA_ALLOW_FILE_SOURCES:
                raise ValueError("CAMERA_ALLOW_FILE_SOURCES must be false in production.")
        if self.REFRESH_COOKIE_SAMESITE == "none" and not self.REFRESH_COOKIE_SECURE:
            raise ValueError("REFRESH_COOKIE_SAMESITE=none requires REFRESH_COOKIE_SECURE=true.")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Retrieve cached application settings instance."""
    return Settings()
