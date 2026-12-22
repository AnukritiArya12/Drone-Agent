"""Result types shared by the evaluation suites, and their Markdown rendering."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""
    #: Set for a documented weakness awaiting a decision. Reported, but does not fail the run.
    known_gap: str | None = None


@dataclass
class SuiteResult:
    name: str
    checks: list[Check] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    #: Why the suite did not run. A skipped suite proves nothing and is never shown as passed.
    skipped: str | None = None

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.passed and c.known_gap is None]

    @property
    def known_gaps(self) -> list[Check]:
        return [c for c in self.checks if not c.passed and c.known_gap is not None]

    @property
    def status(self) -> str:
        if self.skipped:
            return "NOT RUN"
        return "FAIL" if self.failures or not self.checks else "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "status": self.status}


def render_markdown(suites: list[SuiteResult]) -> str:
    lines = ["# Evaluation report", "", "| Suite | Result | Passed | Failed | Known gaps |"]
    lines.append("| --- | --- | --- | --- | --- |")
    for s in suites:
        passed = sum(c.passed for c in s.checks)
        lines.append(
            f"| {s.name} | {s.status} | {passed} | {len(s.failures)} | {len(s.known_gaps)} |"
        )
    for s in suites:
        lines += ["", f"## {s.name}: {s.status}", ""]
        if s.skipped:
            lines.append(f"Not run: {s.skipped}")
        lines += [f"- {key}: {value}" for key, value in s.metrics.items()]
        lines += [f"- **FAILED** {c.name}: {c.detail}" for c in s.failures]
        lines += [f"- Known gap, {c.name}: {c.detail} {c.known_gap}" for c in s.known_gaps]
    return "\n".join(lines) + "\n"
