"""Unit and integration tests for Phase 5 DeepAgents, Skills, and Shared Tools."""

import json
from pathlib import Path
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from surveillance.agents import (
    SurveillanceToolkit,
    build_surveillance_deep_agent,
    discover_skills,
)
from surveillance.core.security import Role, TokenPayload
from surveillance.db.repositories import PropertyRepository
from surveillance.db.session import db_transaction, get_connection, init_db
from surveillance.schemas import GeoPolygon, MonitoringZone, Property, ZoneType
from surveillance.storage.vector_store import SqliteVectorStore


class _DummyToolAwareChatModel(BaseChatModel):
    """Offline mock chat model implementing bind_tools for DeepAgents graph compilation."""

    @property
    def _llm_type(self) -> str:
        return "dummy-tool-aware"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "_DummyToolAwareChatModel":
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        msg = AIMessage(content="Verified against stored surveillance records.")
        return ChatResult(generations=[ChatGeneration(message=msg)])


def _poly() -> GeoPolygon:
    return GeoPolygon(
        coordinates=[[[77.0, 28.0], [77.01, 28.0], [77.01, 28.01], [77.0, 28.01], [77.0, 28.0]]]
    )


def _actor(role: Role, *property_ids: object) -> TokenPayload:
    return TokenPayload(
        sub="user-1",
        username=f"{role.value}_user",
        role=role,
        property_ids=[str(p) for p in property_ids],
        exp=4_102_444_800,
    )


def test_discover_all_seven_skills() -> None:
    skills = discover_skills(Path("skills"))
    expected = {
        "orchestrator-delegation",
        "patrol-planning",
        "drone-operations-safety",
        "vision-activity-analysis",
        "anomaly-classification",
        "alert-triage-escalation",
        "evidence-grounded-querying",
    }
    assert expected.issubset(set(skills.keys()))


def test_surveillance_toolkit_and_deep_agent_compile() -> None:
    conn = init_db(get_connection("sqlite:///:memory:"))
    vstore = SqliteVectorStore(conn)

    with db_transaction(conn):
        prop_repo = PropertyRepository(conn)
        prop = prop_repo.create_property(Property(name="Alpha Base", boundary=_poly()))
        prop_repo.add_zone(
            MonitoringZone(
                property_id=prop.id,
                name="North Gate",
                zone_type=ZoneType.ENTRY_EXIT,
                polygon=_poly(),
            )
        )

    actor = _actor(Role.VIEWER, prop.id)
    toolkit = SurveillanceToolkit(conn=conn, actor=actor, vector_store=vstore).build_tools()
    zones_raw = toolkit["list_properties_and_zones"].invoke({"property_id": str(prop.id)})
    zones_json = json.loads(zones_raw)
    assert zones_json["property"]["name"] == "Alpha Base"
    assert len(zones_json["zones"]) == 1

    events_raw = toolkit["query_activity_events"].invoke({"property_id": str(prop.id)})
    empty_events = json.loads(events_raw)
    assert empty_events["events"] == []
    assert "No matching records" in empty_events["message"]

    graph = build_surveillance_deep_agent(
        conn=conn,
        actor=actor,
        vector_store=vstore,
        skills_dir=Path("skills"),
        model=_DummyToolAwareChatModel(),
        enable_hitl=True,
    )
    out = graph.invoke(
        {"messages": [{"role": "user", "content": f"Summarize property {prop.id}"}]},
        config={"configurable": {"thread_id": "test-thread-1"}},
    )
    assert out["messages"][-1].content == "Verified against stored surveillance records."


def test_tools_enforce_property_isolation_and_return_errors() -> None:
    conn = init_db(get_connection("sqlite:///:memory:"))
    with db_transaction(conn):
        repo = PropertyRepository(conn)
        mine = repo.create_property(Property(name="Mine", boundary=_poly()))
        other = repo.create_property(Property(name="Other Customer", boundary=_poly()))

    tools = SurveillanceToolkit(conn=conn, actor=_actor(Role.VIEWER, mine.id)).build_tools()

    # A prompt-injected request for another tenant's property is refused in code.
    denied = json.loads(tools["list_properties_and_zones"].invoke({"property_id": str(other.id)}))
    assert "lacks access" in denied["error"]
    denied_alerts = json.loads(tools["list_alerts"].invoke({"property_id": str(other.id)}))
    assert "error" in denied_alerts

    # Only authorized properties are listed.
    listed = json.loads(tools["list_authorized_properties"].invoke({}))
    assert [p["name"] for p in listed["properties"]] == ["Mine"]

    # Bad input becomes a readable error, not an exception that kills the agent run.
    bad_uuid = json.loads(tools["list_alerts"].invoke({"property_id": "not-a-uuid"}))
    assert "not a valid property_id" in bad_uuid["error"]
    bad_date = json.loads(
        tools["query_activity_events"].invoke(
            {"property_id": str(mine.id), "start_iso": "yesterday"}
        )
    )
    assert "use the period argument" in bad_date["error"]

    # Enum values are case-insensitive.
    ok = json.loads(
        tools["list_alerts"].invoke(
            {"property_id": str(mine.id), "priority": "high", "status": "OPEN"}
        )
    )
    assert ok["alerts"] == []

    # Viewers cannot propose patrol missions.
    proposal = json.loads(
        tools["propose_patrol_plan"].invoke({"property_id": str(mine.id), "drone_id": str(mine.id)})
    )
    assert "not permitted" in proposal["error"]
