"""Phase 8: the conversational assistant (service + HTTP) with a scripted stand-in model.

The scripted model replaces only the language model. Tools, approvals, checkpoints,
property isolation and the API run for real. Steps that build the final answer read the
tool result the model actually received, so the tests prove tool output reaches the answer.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import MemorySaver

from surveillance.agents.assistant import AssistantError, AssistantService
from surveillance.api.app import create_app
from surveillance.config import Settings
from surveillance.core.security import AuthError, Role, TokenPayload
from surveillance.db.repositories import UserRepository
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.evaluation.demo_site import NOW, Site

Step = AIMessage | Callable[[list[BaseMessage]], AIMessage]


class ScriptedModel(BaseChatModel):
    """Returns scripted messages in order; callables see the conversation so far."""

    script: list[Any] = []
    position: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedModel:
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kw: Any
    ) -> ChatResult:
        step = self.script[self.position]
        self.position += 1
        message = step(messages) if callable(step) else step
        return ChatResult(generations=[ChatGeneration(message=message)])


def call(name: str, **args: Any) -> AIMessage:
    return AIMessage(
        content="", tool_calls=[{"name": name, "args": args, "id": f"c-{uuid4().hex[:6]}"}]
    )


def last_tool_json(messages: list[BaseMessage]) -> dict[str, Any]:
    tool = next(m for m in reversed(messages) if isinstance(m, ToolMessage))
    return json.loads(tool.content)


def answer_from_summary(messages: list[BaseMessage]) -> AIMessage:
    data = last_tool_json(messages)
    if "error" in data:
        return AIMessage(content=f"I could not get the data: {data['error']}")
    labels = ", ".join(f"{k} {v}" for k, v in data["by_label"].items())
    return AIMessage(
        content=f"{data['total_events']} events on {data['range']['label']}: {labels}."
    )


def actor(site: Site, role: Role, sub: str | None = None) -> TokenPayload:
    return TokenPayload(
        sub=sub or str(uuid4()),
        username=role.value,
        role=role,
        property_ids=[str(site.prop.id)],
        exp=4_102_444_800,
    )


def service(
    site: Site, who: TokenPayload, model: ScriptedModel, saver: MemorySaver
) -> AssistantService:
    return AssistantService(
        site.conn, who, lambda: model, saver, skills_dir=Path("skills"), clock=lambda: NOW
    )


@pytest.fixture()
def site() -> Site:
    return Site()


def test_answer_is_built_from_tool_output(site: Site) -> None:
    pid = str(site.prop.id)
    model = ScriptedModel(
        script=[
            call("summarize_activity", property_id=pid, period="today", group_by=["label"]),
            answer_from_summary,
        ]
    )
    who = actor(site, Role.VIEWER)
    reply = service(site, who, model, MemorySaver()).ask(site.prop.id, "What happened today?")
    assert reply.status == "answered"
    assert reply.answer == (
        "5 events on today (2026-12-18): NORMAL 2, DANGEROUS 1, UNCLASSIFIED 1, UNUSUAL 1."
    )
    assert reply.steps == ["called summarize_activity"]
    rows = site.conn.execute(
        "SELECT action, details FROM audit_logs WHERE action = 'assistant.ask'"
    ).fetchall()
    assert rows and "What happened today?" in rows[0]["details"]


def test_tool_errors_and_isolation_reach_the_answer(site: Site) -> None:
    model = ScriptedModel(
        script=[
            call("summarize_activity", property_id=str(site.other.id), period="today"),
            answer_from_summary,
        ]
    )
    reply = service(site, actor(site, Role.VIEWER), model, MemorySaver()).ask(
        site.prop.id, "And the other site?"
    )
    assert "lacks access" in (reply.answer or "")
    with pytest.raises(AuthError):
        service(site, actor(site, Role.VIEWER), model, MemorySaver()).ask(site.other.id, "hi")


def test_conversation_continues_and_is_private_to_its_user(site: Site) -> None:
    saver = MemorySaver()
    model = ScriptedModel(
        script=[
            AIMessage(content="First answer."),
            lambda msgs: AIMessage(
                content=f"I can see {sum(1 for m in msgs if m.type == 'human')} questions."
            ),
            lambda msgs: AIMessage(
                content=f"I can see {sum(1 for m in msgs if m.type == 'human')} questions."
            ),
        ]
    )
    alice = actor(site, Role.VIEWER, sub="alice")
    first = service(site, alice, model, saver).ask(site.prop.id, "one")
    again = service(site, alice, model, saver).ask(site.prop.id, "two", first.conversation_id)
    assert again.answer == "I can see 2 questions."
    # Bob reusing Alice's conversation id starts an empty thread of his own.
    bob = service(site, actor(site, Role.VIEWER, sub="bob"), model, saver)
    assert bob.ask(site.prop.id, "three", first.conversation_id).answer == "I can see 1 questions."


def test_approval_gate(site: Site) -> None:
    pid = str(site.prop.id)
    saver = MemorySaver()

    def approval_script() -> ScriptedModel:
        return ScriptedModel(
            script=[
                call(
                    "request_human_approval",
                    action_summary="Launch event patrol over Vault",
                    property_id=pid,
                    reason="DANGEROUS loitering at 09:00",
                ),
                lambda msgs: AIMessage(
                    content="Result: "
                    + str(next(m for m in reversed(msgs) if isinstance(m, ToolMessage)).content)
                ),
            ]
        )

    operator = actor(site, Role.OPERATOR, sub="op")
    model = approval_script()
    svc = service(site, operator, model, saver)
    paused = svc.ask(site.prop.id, "Send a drone to the vault")
    assert paused.status == "awaiting_approval"
    request = paused.pending_approval["requests"][0]  # type: ignore[index]
    assert request["tool"] == "request_human_approval" and request["action_summary"].startswith(
        "Launch"
    )
    with pytest.raises(AssistantError, match="pending approval"):
        svc.ask(site.prop.id, "something else", paused.conversation_id)
    # Another user cannot answer it: their thread has nothing pending.
    with pytest.raises(AssistantError, match="no pending"):
        service(site, actor(site, Role.OPERATOR, sub="intruder"), model, saver).decide(
            site.prop.id, paused.conversation_id, True
        )
    done = svc.decide(site.prop.id, paused.conversation_id, True)
    assert done.status == "answered" and "approval_requested" in (done.answer or "")
    actions = [r["action"] for r in site.conn.execute("SELECT action FROM audit_logs").fetchall()]
    assert "assistant.approval.approved" in actions

    # Viewers may reject but not approve.
    viewer = actor(site, Role.VIEWER, sub="viewer")
    vsvc = service(site, viewer, approval_script(), saver)
    paused = vsvc.ask(site.prop.id, "Send a drone")
    with pytest.raises(AuthError, match="Only operators"):
        vsvc.decide(site.prop.id, paused.conversation_id, True)
    rejected = vsvc.decide(site.prop.id, paused.conversation_id, False, "Not now")
    assert rejected.status == "answered" and "Not now" in (rejected.answer or "")
    assert rejected.steps == ["request_human_approval was rejected"]


# ---------------------------------------------------------------------- HTTP


@pytest.fixture()
def api(tmp_path: Path) -> dict[str, Any]:
    url = f"sqlite:///{tmp_path / 'p8.db'}"
    conn = init_db(get_connection(url))
    data = Site(conn)
    with db_transaction(conn):
        users = UserRepository(conn)
        users.create_user("viewer1", "viewer-pass", Role.VIEWER, [data.prop.id])
        users.create_user("operator1", "operator-pass", Role.OPERATOR, [data.prop.id])
    conn.close()
    model = ScriptedModel(script=[])
    settings = Settings(
        _env_file=None, database_url=url, media_storage_root=tmp_path / "m", google_api_key=""
    )
    enabled = create_app(
        settings, start_background_workers=False, assistant_model_factory=lambda: model
    )
    disabled = create_app(settings, start_background_workers=False)
    return {
        "client": TestClient(enabled),
        "off": TestClient(disabled),
        "site": data,
        "model": model,
    }


def login(client: TestClient, user: str) -> dict[str, str]:
    token = client.post(
        "/api/v1/auth/token", json={"username": user, "password": user.rstrip("1") + "-pass"}
    )
    return {"Authorization": f"Bearer {token.json()['access_token']}"}


def test_report_endpoints(api: dict[str, Any]) -> None:
    c, site = api["client"], api["site"]
    h = login(c, "viewer1")
    base = f"/api/v1/properties/{site.prop.id}"
    report = c.get(f"{base}/reports", params={"on": "2026-12-18"}, headers=h).json()
    assert report["activity"]["total_events"] == 5 and report["alerts"]["created_in_period"] == 2
    md = c.get(f"{base}/reports", params={"on": "2026-12-18", "format": "markdown"}, headers=h)
    assert md.headers["content-type"].startswith("text/markdown") and "| Vault | 2 | 1 |" in md.text
    cmp = c.get(f"{base}/reports/compare", params={"on": "2026-12-18"}, headers=h).json()
    assert cmp["events"]["previous"] == 3
    custom = c.get(
        f"{base}/reports/compare",
        params={"start": "2026-12-17", "end": "2026-12-18", "compare_on": "2026-12-16"},
        headers=h,
    ).json()
    assert (custom["events"]["current"], custom["events"]["previous"]) == (8, 60)
    summary = c.get(
        f"{base}/activity/summary",
        params={"on": "2026-12-16", "group_by": ["object_class", "label"]},
        headers=h,
    ).json()
    assert summary["groups"][0] == {
        **summary["groups"][0],
        "key": {"object_class": "truck", "label": "NORMAL"},
        "events": 60,
    }
    flight = c.get(f"{base}/missions/{site.mission.id}/flight", headers=h).json()
    assert flight["battery"]["min_pct"] == 92.55
    assert c.get(f"{base}/reports", params={"period": "fortnight"}, headers=h).status_code == 422
    assert c.get(f"/api/v1/properties/{site.other.id}/reports", headers=h).status_code == 403
    assert c.get(f"{base}/time-range", params={"period": "yesterday"}, headers=h).json()["range"][
        "end_is_exclusive"
    ]


def test_assistant_endpoints(api: dict[str, Any]) -> None:
    c, off, site, model = api["client"], api["off"], api["site"], api["model"]
    pid = str(site.prop.id)
    url = f"/api/v1/properties/{pid}/assistant"
    assert off.get("/health").json()["assistant_enabled"] is False
    assert (
        off.post(f"{url}/ask", json={"question": "hi"}, headers=login(off, "viewer1")).status_code
        == 503
    )

    model.script = [
        call(
            "request_human_approval", action_summary="Escalate alert", property_id=pid, reason="r"
        ),
        AIMessage(content="Rejected; nothing was done."),
    ]
    viewer = login(c, "viewer1")
    paused = c.post(f"{url}/ask", json={"question": "Escalate it"}, headers=viewer).json()
    assert paused["status"] == "awaiting_approval"
    cid = paused["conversation_id"]
    assert (
        c.post(f"{url}/{cid}/decision", json={"approve": True}, headers=viewer).status_code == 403
    )
    done = c.post(f"{url}/{cid}/decision", json={"approve": False, "note": "no"}, headers=viewer)
    assert done.json()["answer"] == "Rejected; nothing was done."
    assert (
        c.post(f"{url}/{cid}/decision", json={"approve": False}, headers=viewer).status_code == 409
    )
    assert c.post(f"{url}/ask", json={"question": ""}, headers=viewer).status_code == 422

    model.script, model.position = (
        [lambda msgs: (_ for _ in ()).throw(ConnectionError("provider down"))],
        0,
    )
    failed = c.post(f"{url}/ask", json={"question": "hello"}, headers=viewer)
    assert failed.status_code == 502 and "language model" in failed.json()["detail"]


def test_dashboard_assistant_and_reports_pages(api: dict[str, Any]) -> None:
    from importlib.util import find_spec

    from streamlit.testing.v1 import AppTest

    from surveillance.dashboard.client import DashboardClient

    c, site, model = api["client"], api["site"], api["model"]
    pid = str(site.prop.id)
    model.script, model.position = (
        [
            call("summarize_activity", property_id=pid, on="2026-12-18", group_by=["label"]),
            answer_from_summary,
            call(
                "request_human_approval",
                action_summary="Launch patrol",
                property_id=pid,
                reason="r",
            ),
            AIMessage(content="Approval noted; an operator launches the patrol in Missions."),
        ],
        0,
    )
    dash = DashboardClient(http=c)
    user = dash.login("operator1", "operator-pass")
    spec = find_spec("surveillance.dashboard.app")
    assert spec is not None and spec.origin
    at = AppTest.from_file(spec.origin, default_timeout=60)
    at.session_state["client"], at.session_state["user"] = dash, user
    at.run()
    at.sidebar.selectbox[0].set_value(next(p for p in dash.properties() if p["id"] == pid)).run()
    at.sidebar.radio[0].set_value("Assistant").run()
    at.chat_input[0].set_value("What happened on the 18th?").run()
    assert not at.exception, at.exception
    texts = [m.value for m in at.markdown]
    assert any("5 events on 2026-12-18" in t for t in texts), texts
    at.chat_input[0].set_value("Patrol the vault").run()
    assert any("Approval requested" in m.value for m in at.markdown)
    approve = next(b for b in at.button if b.label == "Approve")
    approve.click().run()
    assert not at.exception and not at.error, [e.value for e in at.error]
    assert any("Approval noted" in m.value for m in at.markdown)
    assert model.position == 4

    at.sidebar.radio[0].set_value("Reports").run()
    at.selectbox(key="report-period").set_value("Custom dates").run()
    assert not at.exception and not at.error, [e.value for e in at.error]
