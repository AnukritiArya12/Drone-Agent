"""FastAPI application factory (versioned under /api/v1).

Run:  uvicorn surveillance.api.app:create_app --factory --port 8000
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.memory import MemorySaver

from surveillance import __version__
from surveillance.agents.assistant import AssistantError
from surveillance.agents.orchestrator import build_default_gemini_model
from surveillance.alerts.service import AlertError
from surveillance.api import (
    routes_alerts,
    routes_assistant,
    routes_auth,
    routes_drones,
    routes_properties,
    routes_reports,
)
from surveillance.api.deps import Runtime
from surveillance.config import Settings, configure_logging, get_settings
from surveillance.core.security import AuthError
from surveillance.db.session import get_connection, init_db
from surveillance.drones.mission_service import MissionError
from surveillance.storage.media_store import LocalMediaStore
from surveillance.workers import DroneFleet, EscalationWorker, MissionRunner

logger = logging.getLogger(__name__)
API_PREFIX = "/api/v1"


def create_app(
    settings: Settings | None = None,
    *,
    start_background_workers: bool = True,
    run_missions_inline: bool = False,
    assistant_model_factory: Callable[[], BaseChatModel] | None = None,
) -> FastAPI:
    """``assistant_model_factory`` overrides the language model (tests, other providers);
    by default Gemini is used when GOOGLE_API_KEY is set, otherwise the assistant is off."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    conn = get_connection(settings.database_url)
    try:
        init_db(conn)
    finally:
        conn.close()

    fleet = DroneFleet.from_settings(settings)
    runtime = Runtime(
        settings=settings,
        fleet=fleet,
        runner=MissionRunner(settings, fleet, run_inline=run_missions_inline),
        escalation=EscalationWorker(settings),
        media_store=LocalMediaStore(settings.media_storage_root),
        checkpointer=MemorySaver(),
        assistant_model_factory=assistant_model_factory or _default_model_factory(settings),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if start_background_workers:
            runtime.escalation.start()
        yield
        if start_background_workers:
            runtime.escalation.stop()

    app = FastAPI(
        title="Property Surveillance & Drone Patrol API",
        version=__version__,
        description="Alerts, missions, drones, events, and evidence. Drones are simulated.",
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.api_cors_origins,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Authorization", "Content-Type"],
    )
    _register_error_handlers(app)

    for module in (
        routes_auth,
        routes_properties,
        routes_drones,
        routes_alerts,
        routes_reports,
        routes_assistant,
    ):
        app.include_router(module.router, prefix=API_PREFIX)

    @app.get("/health", tags=["health"])
    def health() -> dict:
        return {
            "status": "ok",
            "version": __version__,
            "simulated_drones_only": True,
            "assistant_enabled": runtime.assistant_model_factory is not None,
        }

    return app


def _default_model_factory(settings: Settings) -> Callable[[], BaseChatModel] | None:
    if not settings.google_api_key:
        return None
    return build_default_gemini_model


def _register_error_handlers(app: FastAPI) -> None:
    """Map domain errors to HTTP status codes with a consistent ``{"detail": ...}`` body."""

    def handler(code: int):  # type: ignore[no-untyped-def]
        async def respond(request: Request, exc: Exception) -> JSONResponse:
            return JSONResponse(status_code=code, content={"detail": str(exc)})

        return respond

    app.add_exception_handler(AuthError, handler(status.HTTP_403_FORBIDDEN))
    app.add_exception_handler(PermissionError, handler(status.HTTP_403_FORBIDDEN))
    app.add_exception_handler(MissionError, handler(status.HTTP_409_CONFLICT))
    app.add_exception_handler(AlertError, handler(status.HTTP_409_CONFLICT))
    app.add_exception_handler(AssistantError, handler(status.HTTP_409_CONFLICT))
    app.add_exception_handler(ValueError, handler(status.HTTP_422_UNPROCESSABLE_CONTENT))
