"""Environment-driven application configuration using Pydantic Settings."""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# src/surveillance/config.py -> project root. Relative paths in settings resolve against it,
# so the app behaves the same regardless of the current working directory.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

_INSECURE_DEFAULT_SECRET = "dev-insecure-secret-change-in-production-32chars"
_SQLITE_PREFIX = "sqlite:///"


def _resolve(path: Path) -> Path:
    return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()


class Settings(BaseSettings):
    """Centralized, environment-driven configuration.

    No property-specific rules, zone names, or activity thresholds are hardcoded here.
    """

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = Field(default="development")
    app_name: str = Field(default="DroneSurveillanceAgent")
    log_level: str = Field(default="INFO")

    # Security & JWT
    jwt_secret_key: str = Field(default=_INSECURE_DEFAULT_SECRET)
    jwt_algorithm: str = Field(default="HS256")
    jwt_expire_minutes: int = Field(default=120, ge=5)

    # Database
    database_url: str = Field(default="sqlite:///./data/surveillance.db")

    # Storage & Vector Memory
    media_storage_root: Path = Field(default=Path("./data/media"))
    chroma_persist_dir: Path = Field(default=Path("./data/chroma"))
    default_retention_days: int = Field(default=30, ge=1)

    # Agents
    skills_dir: Path = Field(default=Path("./skills"))

    # Flight safety (Phase 6). Hard limits applied on top of each drone's own capabilities.
    regulatory_max_altitude_m: float = Field(default=120.0, gt=0)
    min_flight_altitude_m: float = Field(default=10.0, gt=0)
    landing_reserve_sec: float = Field(default=60.0, ge=0)
    telemetry_interval_sec: float = Field(default=1.0, gt=0)

    # Alerts & notifications (Phase 7)
    escalation_check_interval_sec: float = Field(default=30.0, gt=0)
    webhook_signing_secret: str = Field(default="")
    webhook_allow_http: bool = Field(default=False)  # allow plain http (local testing only)
    webhook_timeout_sec: float = Field(default=5.0, gt=0)
    smtp_host: str = Field(default="")  # empty disables the email channel
    smtp_port: int = Field(default=587)
    smtp_username: str = Field(default="")
    smtp_password: str = Field(default="")
    smtp_from: str = Field(default="")
    smtp_starttls: bool = Field(default=True)

    # API & dashboard (Phase 7)
    api_cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:8501"])
    dashboard_base_url: str = Field(default="http://localhost:8501")
    # Simulated drones fly this many times faster than real time when run from the API.
    # Real-time playback factor for simulated flights in the API; None = instant.
    simulator_speedup: float | None = Field(default=10.0, gt=0)

    # LLM & Observability (Phase 5+)
    llm_provider: str = Field(default="gemini")
    google_api_key: str = Field(default="")
    gemini_model: str = Field(default="gemini-3.5-flash-lite")
    langchain_tracing_v2: bool = Field(default=False)
    langchain_api_key: str = Field(default="")
    langchain_project: str = Field(default="drone-surveillance-agent")

    @model_validator(mode="after")
    def _resolve_paths_and_check_secrets(self) -> Settings:
        self.media_storage_root = _resolve(self.media_storage_root)
        self.chroma_persist_dir = _resolve(self.chroma_persist_dir)
        self.skills_dir = _resolve(self.skills_dir)

        if self.database_url.startswith(_SQLITE_PREFIX):
            raw = self.database_url.removeprefix(_SQLITE_PREFIX)
            if raw != ":memory:":
                self.database_url = f"{_SQLITE_PREFIX}{_resolve(Path(raw)).as_posix()}"

        if self.app_env.lower() == "production" and (
            self.jwt_secret_key == _INSECURE_DEFAULT_SECRET or len(self.jwt_secret_key) < 32
        ):
            raise ValueError(
                "JWT_SECRET_KEY must be set to a random value of at least 32 characters "
                "when APP_ENV=production."
            )
        if self.min_flight_altitude_m >= self.regulatory_max_altitude_m:
            raise ValueError("MIN_FLIGHT_ALTITUDE_M must be below REGULATORY_MAX_ALTITUDE_M.")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached application settings instance."""
    return Settings()


def configure_logging(level: str | None = None) -> None:
    """Configure structured standard logging."""
    log_level = (level or get_settings().log_level).upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
