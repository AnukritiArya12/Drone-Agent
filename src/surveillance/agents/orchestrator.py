"""DeepAgents Main Orchestrator and 6 specialist subagents (Skills-first).

The agent graph is built per authenticated caller: tools are bound to that caller's token,
so property isolation is enforced in code for every tool call.

Every agent's own playbook (SKILL.md) is placed in its system prompt, so following it never
depends on the model choosing to open a file. The orchestrator can also read the other
playbooks on demand through a read-only ``/skills/`` mount.
"""

from __future__ import annotations

import sqlite3
import warnings
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver

from surveillance.agents.skill_loader import discover_skills, load_skill_body
from surveillance.agents.tools import SurveillanceToolkit
from surveillance.config import get_settings
from surveillance.core.security import TokenPayload
from surveillance.schemas.property import Property
from surveillance.storage.vector_store import BaseVectorStore


def build_default_gemini_model() -> BaseChatModel:
    """Create the default Google Gemini chat model from settings."""
    from langchain_google_genai import ChatGoogleGenerativeAI

    # Newer Gemini models ignore temperature and warn on every call; older ones still use it.
    warnings.filterwarnings("ignore", message=".*uses fixed sampling defaults")
    settings = get_settings()
    return ChatGoogleGenerativeAI(
        model=settings.gemini_model,
        google_api_key=settings.google_api_key or None,
        temperature=0.0,
    )


# Tools every agent gets: property lookup and exact time-range resolution.
SHARED_TOOLS = ["list_authorized_properties", "resolve_time_range"]
ORCHESTRATOR_SKILL = "orchestrator-delegation"
SKILLS_MOUNT = "/skills/"

# (name, description, role, skill, specialist tools)
_SPECIALISTS: list[tuple[str, str, str, str, list[str]]] = [
    (
        "property_patrol_agent",
        "Reads property/zone configuration and proposes safety-checked patrol plans.",
        "You are the Property & Patrol Planning Specialist.",
        "patrol-planning",
        [
            "list_properties_and_zones",
            "list_patrol_missions",
            "propose_patrol_plan",
            "request_human_approval",
        ],
    ),
    (
        "drone_operations_agent",
        "Drone status, battery endurance, safety actions, and past flight telemetry.",
        "You are the Drone Operations Specialist.",
        "drone-operations-safety",
        [
            "get_latest_drone_telemetry",
            "get_mission_flight_summary",
            "list_patrol_missions",
            "request_human_approval",
        ],
    ),
    (
        "vision_activity_agent",
        "Explains what the cameras recorded: objects, movement types, durations, evidence.",
        "You are the Vision & Activity Specialist.",
        "vision-activity-analysis",
        ["query_activity_events", "summarize_activity"],
    ),
    (
        "behavioral_anomaly_agent",
        "Explains 5-class anomaly classifications against baselines and zone rules.",
        "You are the Behavioral & Anomaly Analysis Specialist.",
        "anomaly-classification",
        ["query_activity_events", "summarize_activity", "semantic_search_activities"],
    ),
    (
        "alert_management_agent",
        "Triages alerts, explains priority, duplicate merging, history and escalation.",
        "You are the Alert Management Specialist.",
        "alert-triage-escalation",
        ["list_alerts", "get_alert_details", "request_human_approval"],
    ),
    (
        "query_reporting_agent",
        "Answers questions and builds reports and period comparisons from stored records.",
        "You are the Historical Query & Reporting Specialist. Never invent data.",
        "evidence-grounded-querying",
        [
            "list_properties_and_zones",
            "query_activity_events",
            "summarize_activity",
            "semantic_search_activities",
            "list_alerts",
            "get_alert_details",
            "get_latest_drone_telemetry",
            "list_patrol_missions",
            "get_mission_flight_summary",
            "generate_property_report",
            "compare_periods",
        ],
    ),
]


def _playbook(path: Path) -> str:
    return f"\n\n# Your playbook\n\n{load_skill_body(path)}"


def build_surveillance_deep_agent(
    conn: sqlite3.Connection,
    actor: TokenPayload,
    vector_store: BaseVectorStore | None = None,
    skills_dir: Path | str | None = None,
    model: BaseChatModel | str | None = None,
    enable_hitl: bool = True,
    checkpointer: BaseCheckpointSaver | None = None,
    focus_property: Property | None = None,
    clock: Callable[[], datetime] | None = None,
) -> Any:
    """Build the orchestrator graph for one authenticated caller.

    ``checkpointer`` keeps conversation state across calls (share one per process to continue
    threads); ``focus_property`` tells the agent which property the user is looking at.
    """
    skills_root = Path(skills_dir) if skills_dir else get_settings().skills_dir
    skills = discover_skills(skills_root)
    missing = {ORCHESTRATOR_SKILL, *(s[3] for s in _SPECIALISTS)} - set(skills)
    if missing:
        raise FileNotFoundError(f"Missing skills under '{skills_root}': {sorted(missing)}.")

    tools_by_name = SurveillanceToolkit(
        conn=conn, actor=actor, vector_store=vector_store, clock=clock
    ).build_tools()

    subagents = [
        {
            "name": name,
            "description": description,
            "system_prompt": (
                f"{role} Follow the {skill} skill for how to do your work. "
                "Only use records returned by your tools; if a tool returns an error, "
                "report it rather than guessing."
                f"{_playbook(skills[skill].path)}"
            ),
            "tools": [tools_by_name[t] for t in SHARED_TOOLS + tool_names],
        }
        for name, description, role, skill, tool_names in _SPECIALISTS
    ]

    orchestrator_prompt = (
        "You are the Main Orchestrator of the Autonomous AI Property Surveillance & Drone "
        "Patrol System. Understand the user's request, delegate to the right specialist "
        "subagent(s), and synthesize a factual, evidence-grounded answer. "
        f"You are acting for user '{actor.username}' with role '{actor.role.value}'. "
        "Tools enforce property access; use list_authorized_properties to see which "
        "properties this user may query. Flight missions can only be proposed, never "
        "approved or flown, from this conversation. Resolve every time expression with "
        "resolve_time_range; never calculate dates yourself. "
        "Follow your loaded skills for how to execute every workflow."
    )
    if focus_property is not None:
        orchestrator_prompt += (
            f" The user is currently viewing property '{focus_property.name}' "
            f"(property_id {focus_property.id}, timezone {focus_property.timezone}); "
            "use it unless they name another property."
        )
    orchestrator_prompt += _playbook(skills[ORCHESTRATOR_SKILL].path)

    return create_deep_agent(
        model=model or build_default_gemini_model(),
        tools=list(tools_by_name.values()),
        system_prompt=orchestrator_prompt,
        subagents=subagents,
        skills=[SKILLS_MOUNT],
        # Agents see only the skills folder of the real disk, and cannot change it. Everything
        # else they write lives in the conversation state.
        backend=CompositeBackend(
            default=StateBackend(),
            routes={SKILLS_MOUNT: FilesystemBackend(root_dir=skills_root, virtual_mode=True)},
        ),
        permissions=[
            FilesystemPermission(operations=["write"], paths=[f"{SKILLS_MOUNT}**"], mode="deny")
        ],
        interrupt_on=(
            {"request_human_approval": {"allowed_decisions": ["approve", "reject"]}}
            if enable_hitl
            else None
        ),
        checkpointer=checkpointer or MemorySaver(),
        name="surveillance_orchestrator",
    )
