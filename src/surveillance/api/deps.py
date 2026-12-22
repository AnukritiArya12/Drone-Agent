"""Shared API dependencies: runtime state, per-request DB connections, and authentication."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver

from surveillance.alerts.service import AlertService
from surveillance.config import Settings
from surveillance.core.audit import AuditRecord
from surveillance.core.security import (
    AuthError,
    Role,
    TokenPayload,
    authorize_property_access,
    decode_access_token,
)
from surveillance.db.repositories import AuditRepository, UserRepository
from surveillance.db.session import get_connection
from surveillance.drones.mission_service import PatrolMissionService
from surveillance.storage.media_store import LocalMediaStore
from surveillance.workers import (
    DroneFleet,
    EscalationWorker,
    MissionRunner,
    build_alert_service,
    build_mission_service,
)

READ_ROLES = set(Role)
REVIEW_ROLES = {Role.REVIEWER, Role.OPERATOR, Role.ADMIN}
CONTROL_ROLES = {Role.OPERATOR, Role.ADMIN}


@dataclass
class Runtime:
    """Process-wide objects shared by all requests."""

    settings: Settings
    fleet: DroneFleet
    runner: MissionRunner
    escalation: EscalationWorker
    media_store: LocalMediaStore
    checkpointer: BaseCheckpointSaver
    # None when no language model is configured: the assistant endpoints return 503.
    assistant_model_factory: Callable[[], BaseChatModel] | None


def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime


def get_db(runtime: Annotated[Runtime, Depends(get_runtime)]) -> Iterator[sqlite3.Connection]:
    """One connection per request, always closed."""
    conn = get_connection(runtime.settings.database_url)
    try:
        yield conn
    finally:
        conn.close()


_bearer = HTTPBearer(auto_error=False)


def get_actor(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    conn: Annotated[sqlite3.Connection, Depends(get_db)],
) -> TokenPayload:
    """Authenticate the bearer token, then load role and property access from the database
    so deactivation or access changes take effect immediately, not at token expiry."""
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid access token.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized
    try:
        token = decode_access_token(credentials.credentials)
    except AuthError as exc:
        raise unauthorized from exc
    user = UserRepository(conn).get_by_id(token.sub)
    if user is None or not user.is_active:
        raise unauthorized
    return TokenPayload(
        sub=str(user.id),
        username=user.username,
        role=user.role,
        property_ids=[str(p) for p in user.property_ids],
        exp=token.exp,
    )


Db = Annotated[sqlite3.Connection, Depends(get_db)]
Actor = Annotated[TokenPayload, Depends(get_actor)]
RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


def authorize(actor: TokenPayload, property_id: UUID, roles: set[Role] | None = None) -> None:
    """Raise AuthError (-> 403) unless the actor may act on the property."""
    authorize_property_access(actor, property_id, roles)


def alert_service(conn: sqlite3.Connection, runtime: Runtime) -> AlertService:
    return build_alert_service(conn, runtime.settings)


def mission_service(conn: sqlite3.Connection, runtime: Runtime) -> PatrolMissionService:
    return build_mission_service(conn, runtime.settings)


def audit(
    conn: sqlite3.Connection,
    actor: TokenPayload | str,
    action: str,
    resource_type: str,
    resource_id: str,
    property_id: UUID | None = None,
    details: dict[str, str] | None = None,
) -> None:
    AuditRepository(conn).log(
        AuditRecord(
            actor_id=actor.sub if isinstance(actor, TokenPayload) else actor,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            property_id=str(property_id) if property_id else None,
            details=details or {},
        )
    )
    conn.commit()
