"""DeepAgents Main Orchestrator and 6 specialist subagents (Skills-first).

The agent graph is built per authenticated caller: tools are bound to that caller's token,
so property isolation is enforced in code for every tool call.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from deepagents import create_deep_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langgraph.checkpoint.memory import MemorySaver

from surveillance.agents.skill_loader import discover_skills
from surveillance.agents.tools import SurveillanceToolkit
from surveillance.config import get_settings
from surveillance.core.security import TokenPayload
from surveillance.storage.vector_store import BaseVectorStore


def build_default_gemini_model() -> BaseChatModel:
    """Create the default Google Gemini chat model from settings."""
    from langchain_google_genai import ChatGoogleGenerativeAI

    settings = get_settings()
    return ChatGoogleGenerativeAI(
        model=settings.gemini_model,
        google_api_key=settings.google_api_key or None,
        temperature=0.0,
    )


# (name, description, role prompt, skill folder, tool names)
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
        "Monitors drone telemetry, battery endurance, RTH status, and mission progress.",
        "You are the Drone Operations Specialist.",
        "drone-operations-safety",
        ["get_latest_drone_telemetry", "list_patrol_missions", "request_human_approval"],
    ),
    (
        "vision_activity_agent",
        "Inspects visual detections, OCR overlays, and extracted activity events.",
        "You are the Vision & Activity Specialist.",
        "vision-activity-analysis",
        ["query_activity_events"],
    ),
    (
        "behavioral_anomaly_agent",
        "Explains 5-class anomaly classifications against baselines and zone rules.",
        "You are the Behavioral & Anomaly Analysis Specialist.",
        "anomaly-classification",
        ["query_activity_events", "semantic_search_activities"],
    ),
    (
        "alert_management_agent",
        "Triages alerts, checks deduplication, and coordinates human escalation.",
        "You are the Alert Management Specialist.",
        "alert-triage-escalation",
        ["list_alerts", "request_human_approval"],
    ),
    (
        "query_reporting_agent",
        "Answers questions grounded strictly in stored records and media references.",
        "You are the Historical Query & Reporting Specialist. Never invent data.",
        "evidence-grounded-querying",
        [
            "query_activity_events",
            "semantic_search_activities",
            "list_alerts",
            "get_latest_drone_telemetry",
            "list_patrol_missions",
        ],
    ),
]


def build_surveillance_deep_agent(
    conn: sqlite3.Connection,
    actor: TokenPayload,
    vector_store: BaseVectorStore | None = None,
    skills_dir: Path | str | None = None,
    model: BaseChatModel | str | None = None,
    enable_hitl: bool = True,
) -> Any:
    """Build the orchestrator graph for one authenticated caller."""
    skills_root = Path(skills_dir) if skills_dir else get_settings().skills_dir
    if not discover_skills(skills_root):
        raise FileNotFoundError(f"No SKILL.md files found under '{skills_root}'.")

    tools_by_name = SurveillanceToolkit(
        conn=conn, actor=actor, vector_store=vector_store
    ).build_tools()
    shared = ["list_authorized_properties"]

    subagents = [
        {
            "name": name,
            "description": description,
            "system_prompt": (
                f"{role} Follow the {skill} skill for how to do your work. "
                "Only use records returned by your tools; if a tool returns an error, "
                "report it rather than guessing."
            ),
            "tools": [tools_by_name[t] for t in shared + tool_names],
            "skills": [str(skills_root / skill)],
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
        "approved or flown, from this conversation. "
        "Follow your loaded skills for how to execute every workflow."
    )

    return create_deep_agent(
        model=model or build_default_gemini_model(),
        tools=list(tools_by_name.values()),
        system_prompt=orchestrator_prompt,
        subagents=subagents,
        skills=[str(skills_root)],
        interrupt_on={"request_human_approval": True} if enable_hitl else None,
        checkpointer=MemorySaver(),
        name="surveillance_orchestrator",
    )
