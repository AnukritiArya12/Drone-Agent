"""Skill discovery and loader for DeepAgents SKILL.md playbooks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


@dataclass(frozen=True)
class SkillMetadata:
    """Parsed metadata for a DeepAgents SKILL.md playbook."""

    name: str
    description: str
    path: Path


def discover_skills(skills_root: Path | str) -> dict[str, SkillMetadata]:
    """Scan skills_root for <skill-name>/SKILL.md files and parse their frontmatter."""
    root = Path(skills_root)
    if not root.exists():
        return {}

    found: dict[str, SkillMetadata] = {}
    for skill_file in sorted(root.glob("*/SKILL.md")):
        text = skill_file.read_text(encoding="utf-8")
        match = _FRONTMATTER_RE.match(text)
        name = skill_file.parent.name
        description = ""
        if match:
            for line in match.group(1).splitlines():
                if line.startswith("name:"):
                    name = line.split(":", 1)[1].strip()
                elif line.startswith("description:"):
                    description = line.split(":", 1)[1].strip()
        found[name] = SkillMetadata(name=name, description=description, path=skill_file)
    return found


def load_skill_body(skill_path: Path | str) -> str:
    """Load the markdown instructions of a SKILL.md file, without its frontmatter."""
    return _FRONTMATTER_RE.sub("", Path(skill_path).read_text(encoding="utf-8"), count=1).strip()
