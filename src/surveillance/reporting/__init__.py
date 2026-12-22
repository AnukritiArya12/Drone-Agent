"""Phase 8: exact analytics, flight summaries, reports, and period comparisons."""

from surveillance.reporting.analytics import ActivityAnalytics, Dimension
from surveillance.reporting.flights import summarize_flight
from surveillance.reporting.render import render_comparison_markdown, render_report_markdown
from surveillance.reporting.reports import ReportService

__all__ = [
    "ActivityAnalytics",
    "Dimension",
    "ReportService",
    "render_comparison_markdown",
    "render_report_markdown",
    "summarize_flight",
]
