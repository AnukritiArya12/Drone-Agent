"""Reporting endpoints: time ranges, exact activity summaries, reports, comparisons, flights."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse

from surveillance.api.deps import READ_ROLES, Actor, Db, audit, authorize
from surveillance.db.repositories import DroneRepository, PropertyRepository
from surveillance.reporting import (
    ActivityAnalytics,
    Dimension,
    ReportService,
    render_comparison_markdown,
    render_report_markdown,
    summarize_flight,
)
from surveillance.reporting.ranges import parse_period, range_for, resolver_for

router = APIRouter(prefix="/properties/{property_id}", tags=["reports"])

Format = Literal["json", "markdown"]


class RangeArgs:
    """Query parameters shared by every range-based endpoint."""

    def __init__(
        self,
        period: str | None = None,
        on: Annotated[str | None, Query(description="Local date YYYY-MM-DD")] = None,
        start: Annotated[str | None, Query(description="Local date or date-time")] = None,
        end: Annotated[str | None, Query(description="Local date (inclusive) or date-time")] = None,
    ) -> None:
        self.period, self.on, self.start, self.end = period, on, start, end


def _range(conn: Db, property_id: UUID, args: RangeArgs, default: str | None = None):  # type: ignore[no-untyped-def]
    resolver = resolver_for(PropertyRepository(conn), property_id)
    period = args.period or (default if not (args.on or args.start or args.end) else None)
    return range_for(resolver, datetime.now(UTC), period, args.on, args.start, args.end)


@router.get("/time-range")
def time_range(
    property_id: UUID, actor: Actor, conn: Db, args: Annotated[RangeArgs, Depends()]
) -> dict:
    authorize(actor, property_id, READ_ROLES)
    resolver = resolver_for(PropertyRepository(conn), property_id)
    rng = _range(conn, property_id, args, default="today")
    return {
        "now_local": resolver.now_local().isoformat(timespec="seconds"),
        "range": rng.to_dict(),
        "previous_range": resolver.previous(rng).to_dict(),
    }


@router.get("/activity/summary")
def activity_summary(
    property_id: UUID,
    actor: Actor,
    conn: Db,
    args: Annotated[RangeArgs, Depends()],
    group_by: Annotated[list[Dimension], Query()] = [Dimension.ZONE],  # noqa: B006
) -> dict:
    authorize(actor, property_id, READ_ROLES)
    rng = _range(conn, property_id, args, default="today")
    return {"range": rng.to_dict(), **ActivityAnalytics(conn).summarize(property_id, rng, group_by)}


@router.get("/reports", response_model=None)
def report(
    property_id: UUID,
    actor: Actor,
    conn: Db,
    args: Annotated[RangeArgs, Depends()],
    fmt: Annotated[Format, Query(alias="format")] = "json",
) -> dict | PlainTextResponse:
    """Daily/weekly/custom report computed exactly from stored records."""
    authorize(actor, property_id, READ_ROLES)
    rng = _range(conn, property_id, args, default="today")
    data = ReportService(conn).build_report(property_id, rng)
    audit(
        conn,
        actor,
        "report.generate",
        "property",
        str(property_id),
        property_id,
        {"period": rng.label, "format": fmt},
    )
    if fmt == "markdown":
        return PlainTextResponse(render_report_markdown(data), media_type="text/markdown")
    return data


@router.get("/reports/compare", response_model=None)
def compare(
    property_id: UUID,
    actor: Actor,
    conn: Db,
    args: Annotated[RangeArgs, Depends()],
    compare_period: str | None = None,
    compare_on: str | None = None,
    compare_start: str | None = None,
    compare_end: str | None = None,
    fmt: Annotated[Format, Query(alias="format")] = "json",
) -> dict | PlainTextResponse:
    """A period against an earlier one (by default the period immediately before)."""
    authorize(actor, property_id, READ_ROLES)
    current = _range(conn, property_id, args, default="today")
    resolver = resolver_for(PropertyRepository(conn), property_id)
    if compare_period or compare_on or compare_start or compare_end:
        if compare_period:
            parse_period(compare_period)
        previous = range_for(
            resolver, datetime.now(UTC), compare_period, compare_on, compare_start, compare_end
        )
    else:
        previous = resolver.previous(current)
    data = ReportService(conn).compare(property_id, current, previous)
    if fmt == "markdown":
        return PlainTextResponse(render_comparison_markdown(data), media_type="text/markdown")
    return data


@router.get("/missions/{mission_id}/flight")
def mission_flight(property_id: UUID, mission_id: UUID, actor: Actor, conn: Db) -> dict:
    """Flight-controller summary of a mission: battery, distance, health, track."""
    authorize(actor, property_id, READ_ROLES)
    repo = DroneRepository(conn)
    mission = repo.get_mission(property_id, mission_id)
    if mission is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mission not found.")
    return summarize_flight(mission, repo.list_mission_telemetry(mission_id, limit=None))
