"""Conversational access to the surveillance agent for authenticated users (API/dashboard).

Each conversation is a LangGraph thread stored in a shared checkpointer. Thread IDs are
prefixed with the user's ID and the property, so one user can never continue or read another
user's conversation, and records of one property never carry over into another's. When the
agent calls ``request_human_approval`` the run pauses; the reply carries the pending request
and the user approves or rejects it with ``decide``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from surveillance.agents.orchestrator import build_surveillance_deep_agent
from surveillance.core.audit import AuditRecord
from surveillance.core.security import AuthError, Role, TokenPayload, authorize_property_access
from surveillance.db.repositories import AuditRepository, PropertyRepository
from surveillance.storage.vector_store import BaseVectorStore

APPROVER_ROLES = {Role.OPERATOR, Role.ADMIN}
MAX_QUESTION_CHARS = 2000


class AssistantError(RuntimeError):
    """Raised for conversation-state problems (nothing pending, unknown conversation)."""


@dataclass
class AssistantReply:
    conversation_id: str
    status: str  # "answered" | "awaiting_approval"
    answer: str | None
    pending_approval: dict[str, Any] | None = None
    steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "status": self.status,
            "answer": self.answer,
            "pending_approval": self.pending_approval,
            "steps": self.steps,
        }


class AssistantService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        actor: TokenPayload,
        model_factory: Callable[[], BaseChatModel],
        checkpointer: BaseCheckpointSaver,
        skills_dir: Path | str | None = None,
        vector_store: BaseVectorStore | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.conn = conn
        self.actor = actor
        self.model_factory = model_factory
        self.checkpointer = checkpointer
        self.skills_dir = skills_dir
        self.vector_store = vector_store
        self.clock = clock
        self.audit = AuditRepository(conn)

    # ------------------------------------------------------------------ public API

    def ask(
        self, property_id: UUID, question: str, conversation_id: str | None = None
    ) -> AssistantReply:
        authorize_property_access(self.actor, property_id)
        question = question.strip()
        if not question:
            raise ValueError("Question must not be empty.")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValueError(f"Question is longer than {MAX_QUESTION_CHARS} characters.")
        conversation_id = conversation_id or str(uuid4())
        graph, config = self._graph(property_id, conversation_id)
        if self._pending(graph, config):
            raise AssistantError("Answer the pending approval request before asking again.")
        before = self._message_count(graph, config)
        graph.invoke({"messages": [{"role": "user", "content": question}]}, config=config)
        self._log("assistant.ask", property_id, conversation_id, {"question": question[:200]})
        return self._reply(graph, config, conversation_id, before)

    def decide(
        self, property_id: UUID, conversation_id: str, approve: bool, note: str | None = None
    ) -> AssistantReply:
        authorize_property_access(self.actor, property_id)
        if approve and self.actor.role not in APPROVER_ROLES:
            raise AuthError("Only operators and admins can approve requested actions.")
        graph, config = self._graph(property_id, conversation_id)
        pending = self._pending(graph, config)
        if not pending:
            raise AssistantError("This conversation has no pending approval request.")
        count = len(pending[0].value.get("action_requests", []))
        decision: dict[str, Any] = {"type": "approve"} if approve else {"type": "reject"}
        if not approve and note:
            decision["message"] = note
        before = self._message_count(graph, config)
        graph.invoke(Command(resume={"decisions": [decision] * count}), config=config)
        self._log(
            "assistant.approval." + ("approved" if approve else "rejected"),
            property_id,
            conversation_id,
            {"requests": str(_requests(pending)), "note": note or ""},
        )
        return self._reply(graph, config, conversation_id, before)

    # ------------------------------------------------------------------ internals

    def _graph(self, property_id: UUID, conversation_id: str) -> tuple[Any, dict[str, Any]]:
        try:
            UUID(conversation_id)
        except ValueError as exc:
            raise ValueError("conversation_id must be a UUID.") from exc
        prop = PropertyRepository(self.conn).get_property(property_id)
        if prop is None:
            raise ValueError(f"Property {property_id} not found.")
        graph = build_surveillance_deep_agent(
            conn=self.conn,
            actor=self.actor,
            vector_store=self.vector_store,
            skills_dir=self.skills_dir,
            model=self.model_factory(),
            checkpointer=self.checkpointer,
            focus_property=prop,
            clock=self.clock,
        )
        # Another user's (or property's) conversation ID resolves to a different thread.
        thread_id = f"{self.actor.sub}:{property_id}:{conversation_id}"
        return graph, {"configurable": {"thread_id": thread_id}, "recursion_limit": 60}

    @staticmethod
    def _pending(graph: Any, config: dict[str, Any]) -> list[Any]:
        return list(graph.get_state(config).interrupts)

    @staticmethod
    def _message_count(graph: Any, config: dict[str, Any]) -> int:
        return len(graph.get_state(config).values.get("messages", []))

    def _reply(
        self, graph: Any, config: dict[str, Any], conversation_id: str, before: int
    ) -> AssistantReply:
        state = graph.get_state(config)
        new_messages: list[BaseMessage] = state.values.get("messages", [])[before:]
        steps = _steps(new_messages)
        pending = list(state.interrupts)
        if pending:
            return AssistantReply(
                conversation_id,
                "awaiting_approval",
                _last_ai_text(new_messages),
                {"requests": _requests(pending)},
                steps,
            )
        return AssistantReply(conversation_id, "answered", _last_ai_text(new_messages), None, steps)

    def _log(
        self, action: str, property_id: UUID, conversation_id: str, details: dict[str, str]
    ) -> None:
        self.audit.log(
            AuditRecord(
                actor_id=self.actor.sub,
                action=action,
                resource_type="assistant_conversation",
                resource_id=conversation_id,
                property_id=str(property_id),
                details=details,
            )
        )
        self.conn.commit()


def _requests(interrupts: list[Any]) -> list[dict[str, Any]]:
    """The arguments of each paused approval request."""
    return [
        {"tool": r.get("name"), **r.get("args", {})}
        for i in interrupts
        for r in i.value.get("action_requests", [])
    ]


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # provider content blocks
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    return str(content)


def _last_ai_text(messages: list[BaseMessage]) -> str | None:
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and not msg.tool_calls:
            text = _text(msg.content).strip()
            if text:
                return text
    return None


def _steps(messages: list[BaseMessage]) -> list[str]:
    """Readable trace of tool calls and delegations made during this turn."""
    steps: list[str] = []
    for msg in messages:
        if isinstance(msg, AIMessage):
            for call in msg.tool_calls:
                if call["name"] == "task":
                    steps.append(f"delegated to {call['args'].get('subagent_type', '?')}")
                else:
                    steps.append(f"called {call['name']}")
        elif isinstance(msg, ToolMessage) and getattr(msg, "status", "") == "error":
            outcome = "was rejected" if msg.name == "request_human_approval" else "failed"
            steps.append(f"{msg.name} {outcome}")
    return steps
