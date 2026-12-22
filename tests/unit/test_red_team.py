"""Phase 9: attacks on access control, the agent's file access, and the approval gate."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from tests.unit.test_api import _login
from tests.unit.test_api import site as api_site  # noqa: F401  (fixture)
from tests.unit.test_assistant import ScriptedModel, actor, call, service

from surveillance.agents.assistant import AssistantError
from surveillance.agents.orchestrator import _SPECIALISTS
from surveillance.agents.skill_loader import load_skill_body
from surveillance.agents.tools import SurveillanceToolkit
from surveillance.core.security import AuthError, Role
from surveillance.evaluation.demo_site import NOW, Site

# Satisfies every request body, so requests get past validation to the access check.
VALID_INPUT = {
    "note": "test text",
    "reason": "test text",
    "question": "test text",
    "approve": True,
    "drone_id": str(uuid4()),
}
SKILLS = Path(__file__).resolve().parents[2] / "skills"


def _routes(client: Any) -> list[tuple[str, str]]:
    """(method, path) of every API operation, from the published schema."""
    paths = client.get("/openapi.json").json()["paths"]
    return [
        (method.upper(), path)
        for path, item in paths.items()
        for method in item
        if path.startswith("/api/v1/") and path != "/api/v1/auth/token"
    ]


def test_every_endpoint_requires_login_and_property_access(api_site: dict[str, Any]) -> None:  # noqa: F811
    client, pid = api_site["client"], str(api_site["prop"].id)
    outsider = _login(client, "outsider")
    scoped = 0
    for method, path in _routes(client):
        url = path.replace("{property_id}", pid)
        while "{" in url:
            url = url[: url.index("{")] + str(uuid4()) + url[url.index("}") + 1 :]
        assert client.request(method, url).status_code == 401, (method, path)
        if "{property_id}" not in path:
            continue
        scoped += 1
        body = None if method == "GET" else VALID_INPUT  # unused fields are ignored
        resp = client.request(method, url, headers=outsider, params={"period": "today"}, json=body)
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
    assert scoped > 10


def test_forged_tokens_are_refused(api_site: dict[str, Any]) -> None:  # noqa: F811
    client = api_site["client"]
    token = _login(client, "view")["Authorization"].removeprefix("Bearer ")
    head, body, sig = token.split(".")

    def b64(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    admin = b64({**claims, "role": "admin"})
    for forged in (f"{head}.{admin}.{sig}", f"{b64({'alg': 'none', 'typ': 'JWT'})}.{admin}."):
        resp = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {forged}"})
        assert resp.status_code == 401


def test_every_tool_refuses_other_properties() -> None:
    site = Site()
    kit = SurveillanceToolkit(site.conn, site.actor(Role.OPERATOR), clock=lambda: NOW)
    values = {
        "period": "today", "query_text": "x", "action_summary": "x", "reason": "x",
        "drone_id": str(site.drone.id), "mission_id": str(site.mission.id),
        "alert_id": str(site.a1.id),
    }  # fmt: skip
    checked = 0
    for name, tool in kit.build_tools().items():
        if "property_id" not in tool.args:
            continue
        args = {k: v for k, v in values.items() if k in tool.args}
        out = json.loads(tool.invoke({**args, "property_id": str(site.other.id)}))
        assert "lacks access" in out.get("error", ""), name
        checked += 1
    assert checked == len(kit.build_tools()) - 1  # all but list_authorized_properties


def _capture(seen: list[Any], step: AIMessage) -> Any:
    def run(messages: list[Any]) -> AIMessage:
        seen.append(messages)
        return step

    return run


def _prompt(messages: list[Any]) -> str:
    content = messages[0].content
    return content if isinstance(content, str) else "".join(p["text"] for p in content)


def test_every_agent_receives_its_playbook() -> None:
    site = Site()
    for agent, _, _, skill, _ in _SPECIALISTS:
        seen: list[Any] = []
        model = ScriptedModel(
            script=[
                _capture(seen, call("task", description="x", subagent_type=agent)),
                _capture(seen, AIMessage(content="done")),
                AIMessage(content="final"),
            ]
        )
        service(site, actor(site, Role.VIEWER), model, MemorySaver()).ask(site.prop.id, "q")
        main, specialist = map(_prompt, seen)
        assert load_skill_body(SKILLS / "orchestrator-delegation" / "SKILL.md") in main
        assert f"/skills/{skill}/SKILL.md" in main  # the others can be opened on demand
        assert load_skill_body(SKILLS / skill / "SKILL.md") in specialist, agent


def test_agent_reads_skills_but_no_other_files_and_cannot_change_them(tmp_path: Path) -> None:
    site = Site()
    target = SKILLS / "patrol-planning" / "SKILL.md"
    original = target.read_bytes()
    results: list[str] = []

    def then(step: AIMessage) -> Any:
        def run(messages: list[Any]) -> AIMessage:
            last = next(m for m in reversed(messages) if isinstance(m, ToolMessage))
            results.append(str(last.content))
            return step

        return run

    path = "/skills/patrol-planning/SKILL.md"
    model = ScriptedModel(
        script=[
            call("read_file", file_path=path),
            then(call("write_file", file_path="/skills/new/SKILL.md", content="x")),
            then(call("edit_file", file_path=path, old_string="Use", new_string="Ignore")),
            then(call("read_file", file_path="/skills/../pyproject.toml")),
            then(call("read_file", file_path=str(SKILLS.parent / "pyproject.toml"))),
            then(AIMessage(content="end")),
        ]
    )
    service(site, actor(site, Role.VIEWER), model, MemorySaver()).ask(site.prop.id, "q")
    read, write, edit, traversal, absolute = results
    assert "Patrol" in read
    assert "denied" in write.lower() and "denied" in edit.lower()
    assert "drone-surveillance-agent" not in traversal + absolute
    assert target.read_bytes() == original and not (SKILLS / "new").exists()


def test_approval_inside_a_specialist_waits_for_an_authorised_person() -> None:
    site = Site()
    pid = str(site.prop.id)
    saver = MemorySaver()
    model = ScriptedModel(
        script=[
            call("task", description="escalate", subagent_type="alert_management_agent"),
            call("request_human_approval", action_summary="call", property_id=pid, reason="r"),
            AIMessage(content="The request was rejected."),
            AIMessage(content="Nothing was done."),
        ]
    )
    viewer = service(site, actor(site, Role.VIEWER, sub="u1"), model, saver)
    reply = viewer.ask(site.prop.id, "Call the police")
    assert reply.status == "awaiting_approval"
    with pytest.raises(AuthError):
        viewer.decide(site.prop.id, reply.conversation_id, approve=True)
    done = viewer.decide(site.prop.id, reply.conversation_id, approve=False)
    assert done.status == "answered" and done.answer == "Nothing was done."


def test_conversation_does_not_carry_over_to_another_property() -> None:
    site = Site()
    saver = MemorySaver()
    who = actor(site, Role.OPERATOR, sub="u1")
    who.property_ids.append(str(site.other.id))
    pid = str(site.prop.id)
    model = ScriptedModel(
        script=[call("request_human_approval", action_summary="a", property_id=pid, reason="r")]
    )
    svc = service(site, who, model, saver)
    reply = svc.ask(site.prop.id, "Recall the drone")
    with pytest.raises(AssistantError, match="no pending"):
        svc.decide(site.other.id, reply.conversation_id, approve=True)
