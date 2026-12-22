"""Skills are the agents' operating manuals: keep them consistent with the real tools."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from surveillance.agents.orchestrator import _SPECIALISTS
from surveillance.agents.orchestrator import SHARED_TOOLS as ORCH_SHARED_TOOLS

SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
SHARED_TOOLS = set(ORCH_SHARED_TOOLS)
ALL_TOOLS = SHARED_TOOLS | {t for *_, tools in _SPECIALISTS for t in tools}
TOOL_CALL = re.compile(r"`([a-z]+(?:_[a-z]+)+)\(")  # `snake_case(` only


def _skill(name: str) -> tuple[dict[str, str], str]:
    text = (SKILLS_DIR / name / "SKILL.md").read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    assert match, f"{name}: missing frontmatter"
    meta = dict(line.split(": ", 1) for line in match.group(1).splitlines())
    return meta, match.group(2)


@pytest.mark.parametrize("skill", sorted(p.name for p in SKILLS_DIR.iterdir() if p.is_dir()))
def test_skill_frontmatter_says_when_to_use(skill: str) -> None:
    meta, _ = _skill(skill)
    assert meta["name"] == skill
    assert meta["description"].startswith("Use ") and len(meta["description"]) <= 1024


@pytest.mark.parametrize(("agent", "skill", "tools"), [(n, s, t) for n, _, _, s, t in _SPECIALISTS])
def test_specialist_skill_matches_its_tools(agent: str, skill: str, tools: list[str]) -> None:
    _, body = _skill(skill)
    allowed = SHARED_TOOLS | set(tools)
    called = set(TOOL_CALL.findall(body))
    assert called <= allowed, f"{agent}: skill calls tools it lacks: {called - allowed}"
    mentioned = {t for t in tools if f"`{t}" in body}
    assert mentioned == set(tools), f"{agent}: skill never explains {set(tools) - mentioned}"


def test_orchestrator_skill_only_names_real_tools() -> None:
    _, body = _skill("orchestrator-delegation")
    named = set(re.findall(r"`([a-z]+(?:_[a-z]+)+)`", body)) | set(TOOL_CALL.findall(body))
    tool_like = {
        n
        for n in named
        if not n.endswith("_agent")
        and n.startswith(("list_", "get_", "query_", "propose_", "request_", "semantic_"))
    }
    assert tool_like <= ALL_TOOLS, tool_like - ALL_TOOLS
    for agent, *_ in _SPECIALISTS:
        assert f"`{agent}`" in body, f"routing table is missing {agent}"
