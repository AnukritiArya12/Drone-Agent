"""Natural-language assistant endpoints (the DeepAgents orchestrator over HTTP)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from surveillance.agents.assistant import (
    MAX_QUESTION_CHARS,
    AssistantError,
    AssistantReply,
    AssistantService,
)
from surveillance.api.deps import READ_ROLES, Actor, Db, RuntimeDep, authorize
from surveillance.core.security import AuthError, TokenPayload

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/properties/{property_id}/assistant", tags=["assistant"])


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    conversation_id: UUID | None = None


class DecisionRequest(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=1000)


def _service(conn: Db, actor: TokenPayload, runtime: RuntimeDep) -> AssistantService:
    if runtime.assistant_model_factory is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The assistant is not configured: set GOOGLE_API_KEY (or another model) on the API.",
        )
    return AssistantService(
        conn,
        actor,
        runtime.assistant_model_factory,
        runtime.checkpointer,
        skills_dir=runtime.settings.skills_dir,
    )


# Expected outcomes the app's error handlers map to 403/409/422.
_DOMAIN_ERRORS = (AuthError, AssistantError, ValueError, PermissionError)


def _run(fn: Callable[..., AssistantReply], *args: Any) -> dict[str, Any]:
    """Anything else (provider outage, bad model output) becomes 502, not an opaque 500."""
    try:
        return fn(*args).to_dict()
    except _DOMAIN_ERRORS:
        raise
    except Exception as exc:
        logger.exception("Assistant model call failed")
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The language model call failed.") from exc


@router.post("/ask")
def ask(property_id: UUID, body: AskRequest, actor: Actor, conn: Db, runtime: RuntimeDep) -> dict:
    """Ask a question. Continue a conversation by sending its conversation_id."""
    authorize(actor, property_id, READ_ROLES)
    service = _service(conn, actor, runtime)
    cid = str(body.conversation_id) if body.conversation_id else None
    return _run(service.ask, property_id, body.question, cid)


@router.post("/{conversation_id}/decision")
def decide(
    property_id: UUID,
    conversation_id: UUID,
    body: DecisionRequest,
    actor: Actor,
    conn: Db,
    runtime: RuntimeDep,
) -> dict:
    """Approve or reject the action the assistant asked approval for."""
    authorize(actor, property_id, READ_ROLES)
    service = _service(conn, actor, runtime)
    return _run(service.decide, property_id, str(conversation_id), body.approve, body.note)
