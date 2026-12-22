"""Command line: ``python -m surveillance.evaluation [--suite NAME ...] [--out DIR]``.

Everything runs on an in-memory demo site; the application database is never opened. The
assistant suite sends that demo data to the configured language model.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from surveillance.agents.orchestrator import build_default_gemini_model
from surveillance.config import get_settings
from surveillance.evaluation.assistant import CASES, run_assistant_suite
from surveillance.evaluation.classification import run_classification_suite
from surveillance.evaluation.flight import run_flight_suite
from surveillance.evaluation.results import SuiteResult, render_markdown

SUITES = ("classification", "flight", "assistant")


def main(argv: list[str] | None = None) -> int:
    """Return 1 if any check failed or a suite asked for by name could not run, else 0."""
    parser = argparse.ArgumentParser(prog="python -m surveillance.evaluation")
    parser.add_argument("--suite", choices=SUITES, action="append", help="default: all")
    parser.add_argument("--flights", type=int, default=220, help="simulated flights")
    parser.add_argument("--seed", type=int, default=9, help="seed for the flight suite")
    parser.add_argument("--case", action="append", help="assistant: only this question")
    parser.add_argument("--out", type=Path, help="write report.md and report.json here")
    args = parser.parse_args(argv)
    if args.flights < 1:
        parser.error("--flights must be at least 1")

    cases = [c for c in CASES if not args.case or c.name in args.case]
    unknown = set(args.case or []) - {c.name for c in CASES}
    if unknown:
        parser.error(f"unknown case(s) {sorted(unknown)}; choose from {[c.name for c in CASES]}")

    results: list[SuiteResult] = []
    for name in args.suite or SUITES:
        print(f"Running {name} ...", file=sys.stderr, flush=True)
        if name == "classification":
            results.append(run_classification_suite())
        elif name == "flight":
            results.append(run_flight_suite(args.flights, args.seed))
        else:
            factory = build_default_gemini_model if get_settings().google_api_key else None
            results.append(run_assistant_suite(factory, cases))

    report = render_markdown(results)
    print(report)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "report.md").write_text(report, encoding="utf-8")
        (args.out / "report.json").write_text(
            json.dumps([r.to_dict() for r in results], indent=2, default=str), encoding="utf-8"
        )
    not_run = args.suite and any(r.skipped for r in results)
    return 1 if not_run or any(r.failures for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
