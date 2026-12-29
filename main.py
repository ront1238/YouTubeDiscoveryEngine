from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import ValidationError

from discovery.analytics import (
    AnalyticsConfig,
    AnalyticsEngine,
    AnalyticsResult,
    build_report,
    filter_rows,
    select_ranked,
    select_section,
)
from discovery.collector import Collector, YouTubeClient, safe_error_message
from discovery.config import ConfigurationError, get_settings
from discovery.monitoring import (
    MonitorRuntime,
    MonitorStore,
    MonitoringConfigurationError,
    TelegramBotClient,
    get_monitoring_config,
)
from discovery.ai import (
    AIAnalystService,
    AIConfig,
    AIConfigurationError,
    create_database_backup,
    create_stage6_backup,
    get_ai_config,
)
from discovery.ai.budget import BudgetLimitExceeded
from discovery.ai.providers import provider_readiness
from discovery.database import Database, Repository
from discovery.database.migrations import get_schema_version, upgrade_database
from discovery.database.records import (
    CONTENT_TYPES,
    normalize_search_query,
)
from discovery.timeutils import parse_utc, utc_now
from discovery.analytics.selection import FORMAT_FILTERS, SORT_FIELDS
from discovery.opportunities import (
    NEWCOMER_CATEGORIES,
    OPPORTUNITY_CATEGORIES,
    OPPORTUNITY_SORT_FIELDS,
    OpportunityConfig,
    OpportunityEngine,
    OpportunityResult,
    select_opportunities,
)
from discovery.patterns import (
    BudgetGuard,
    PatternAnalysisEngine,
    Stage8Config,
    Stage8Scheduler,
    Stage8Worker,
)
from discovery.vision.thumbnails import ThumbnailStore
from discovery.trends import (
    TREND_SORT_FIELDS,
    TREND_STATUSES,
    TrendConfig,
    TrendEngine,
    TrendResult,
    select_trends,
)

QUERY_EDITABLE_FIELDS = (
    "phrase",
    "language",
    "region",
    "published_within_days",
    "order",
    "category_id",
    "content_type",
)


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def int_between(minimum: int, maximum: int):
    def parse(value: str) -> int:
        try:
            parsed = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("must be an integer") from exc
        if not minimum <= parsed <= maximum:
            raise argparse.ArgumentTypeError(
                f"must be between {minimum} and {maximum}"
            )
        return parsed

    return parse


def float_between(minimum: float, maximum: float):
    def parse(value: str) -> float:
        try:
            parsed = float(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError("must be a number") from exc
        if not minimum <= parsed <= maximum:
            raise argparse.ArgumentTypeError(
                f"must be between {minimum} and {maximum}"
            )
        return parsed

    return parse


def timestamp_argument(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise argparse.ArgumentTypeError("must be an ISO-8601 timestamp")
    parsed = parse_utc(value)
    if parsed is None:
        raise argparse.ArgumentTypeError("must be an ISO-8601 timestamp")
    return parsed


def nullable_positive_int(value: str) -> int | None:
    if value.strip().lower() in {"none", "null", "0"}:
        return None
    return positive_int(value)


def search_order(value: str) -> str:
    try:
        return str(normalize_search_query(phrase="x", order=value)["order"])
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _clearable(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if not text or text.lower() in {"none", "null"}:
        return None
    return text


def _add_discover_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-queries", type=int_between(1, 100), default=None)
    parser.add_argument("--max-pages", type=int_between(1, 50), default=None)
    parser.add_argument("--results-per-query", type=int_between(1, 50), default=None)


def _add_refresh_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--video-limit", type=int_between(1, 100000), default=None)
    parser.add_argument("--channel-limit", type=int_between(1, 100000), default=None)


def _add_analytics_arguments(
    parser: argparse.ArgumentParser, *, include_sort: bool
) -> None:
    parser.add_argument(
        "--period-days",
        "--period",
        dest="period_days",
        type=int_between(1, 3650),
        default=30,
        metavar="DAYS",
        help="analysis period in days (default: 30)",
    )
    parser.add_argument(
        "--min-confidence",
        type=float_between(0.0, 1.0),
        default=0.5,
        metavar="0..1",
        help="minimum Data Confidence for viral flags (default: 0.5)",
    )
    parser.add_argument("--format", choices=FORMAT_FILTERS, default="all")
    parser.add_argument("--language", default=None, help="e.g. en, ru, pt-br")
    parser.add_argument(
        "--as-of",
        type=timestamp_argument,
        default=None,
        metavar="ISO8601",
        help="point-in-time cutoff; only snapshots with captured_at <= as_of are used",
    )
    if include_sort:
        parser.add_argument(
            "--sort",
            choices=tuple(SORT_FIELDS),
            default="velocity",
            help="rank by velocity, acceleration or outlier score",
        )


def _add_query_value_arguments(
    parser: argparse.ArgumentParser, *, editing: bool
) -> None:
    default = argparse.SUPPRESS if editing else None
    parser.add_argument("--language", default=default)
    parser.add_argument("--region", default=default)
    parser.add_argument(
        "--published-within-days",
        type=nullable_positive_int,
        default=default,
        metavar="N|none",
    )
    parser.add_argument(
        "--order",
        type=search_order,
        default=default,
        metavar="ORDER",
        help="date, rating, relevance, title, videoCount/view_count, viewCount",
    )
    parser.add_argument("--category-id", default=default)
    parser.add_argument("--content-type", choices=CONTENT_TYPES, default=default)


def _add_ai_arguments(sub) -> None:
    ai = sub.add_parser(
        "ai",
        aliases=["analyst"],
        help="Stage 6 AI Analyst: analyze trends/opportunities, concepts, history, budget, export",
    )
    ai_sub = ai.add_subparsers(dest="ai_command", required=True)

    def add_target_analysis_parser(name, aliases, id_name, flag_name, help_text):
        parser = ai_sub.add_parser(name, aliases=aliases, help=help_text)
        parser.add_argument(id_name, nargs="?", type=positive_int, default=None)
        parser.add_argument(
            flag_name, dest=f"{id_name}_option", type=positive_int, default=None
        )
        parser.add_argument("--as-of", type=timestamp_argument, default=None, metavar="ISO8601")
        parser.add_argument("--regenerate", action="store_true")
        parser.add_argument("--no-concepts", action="store_true")
        parser.add_argument("--max-concepts", type=int_between(1, 20), default=3)
        return parser

    add_target_analysis_parser(
        "trend",
        ["analyze-trend"],
        "trend_id",
        "--trend-id",
        "Analyze one stored trend (deterministic by default, grounded LLM if enabled)",
    )
    add_target_analysis_parser(
        "opportunity",
        ["analyze-opportunity"],
        "opportunity_id",
        "--opportunity-id",
        "Analyze one stored opportunity",
    )
    top = ai_sub.add_parser(
        "top",
        aliases=["analyze-top", "portfolio"],
        help="Analyze the top opportunities from the latest opportunity run",
    )
    top.add_argument("--limit", type=positive_int, default=5)
    top.add_argument("--as-of", type=timestamp_argument, default=None, metavar="ISO8601")
    top.add_argument("--regenerate", action="store_true")
    top.add_argument("--no-concepts", action="store_true")
    top.add_argument("--max-concepts", type=int_between(1, 20), default=3)

    def add_concept_parser(name, aliases, help_text, *, regenerate_default=False):
        parser = ai_sub.add_parser(name, aliases=aliases, help=help_text)
        parser.add_argument("--trend-id", type=positive_int, default=None)
        parser.add_argument("--opportunity-id", type=positive_int, default=None)
        parser.add_argument("--analysis-id", type=positive_int, default=None)
        parser.add_argument("--as-of", type=timestamp_argument, default=None, metavar="ISO8601")
        parser.add_argument(
            "--regenerate",
            "--force",
            dest="regenerate",
            action="store_true",
            default=regenerate_default,
        )
        parser.add_argument("--max-concepts", type=int_between(1, 20), default=3)
        return parser

    add_concept_parser(
        "concepts",
        ["generate-concepts"],
        "Generate concepts and priorities for a trend, opportunity or saved analysis",
    )
    add_concept_parser(
        "regenerate-concepts",
        ["regenerate"],
        "Regenerate concepts (increments run attempt; history is preserved)",
        regenerate_default=True,
    )

    history = ai_sub.add_parser(
        "history", aliases=["analyses"], help="List saved AI analysis runs"
    )
    history.add_argument("--limit", type=positive_int, default=20)
    history.add_argument("--json", action="store_true", dest="as_json")

    concept_list = ai_sub.add_parser(
        "list-concepts", aliases=["concepts-list"], help="List saved AI concepts"
    )
    concept_list.add_argument("--limit", type=positive_int, default=50)
    concept_list.add_argument("--status", default=None, help="manual_review_status filter")
    concept_list.add_argument("--json", action="store_true", dest="as_json")

    budget = ai_sub.add_parser(
        "budget", aliases=["budget-status"], help="Show persistent AI budget usage"
    )
    budget.add_argument("--day", default=None, help="budget day YYYY-MM-DD (default today UTC)")
    budget.add_argument("--run-id", type=positive_int, default=None)
    budget.add_argument("--json", action="store_true", dest="as_json")

    usage = ai_sub.add_parser(
        "usage", aliases=["ai-usage"], help="Show persistent AI call ledger entries"
    )
    usage.add_argument("--run-id", type=positive_int, default=None)
    usage.add_argument("--day", default=None)
    usage.add_argument("--status", default=None)
    usage.add_argument("--limit", type=positive_int, default=20)
    usage.add_argument("--json", action="store_true", dest="as_json")

    export = ai_sub.add_parser(
        "export", help="Export a saved analysis to JSON or Markdown"
    )
    export.add_argument("--run-id", type=positive_int, default=None)
    export.add_argument("--analysis-id", type=positive_int, default=None)
    export.add_argument(
        "--format",
        choices=("json", "markdown", "md"),
        default="json",
        dest="export_format",
    )
    export.add_argument("--output", "-o", default=None)

    config_parser = ai_sub.add_parser(
        "config", aliases=["check-config"], help="Check AI configuration (no secrets shown)"
    )
    config_parser.add_argument("--json", action="store_true", dest="as_json")

    provider_parser = ai_sub.add_parser(
        "provider",
        aliases=["provider-check", "check-provider"],
        help="Check AI provider readiness without network calls",
    )
    provider_parser.add_argument("--json", action="store_true", dest="as_json")

    backup_parser = ai_sub.add_parser(
        "backup", help="Create a verified database backup (no downgrade is performed)"
    )
    backup_parser.add_argument(
        "--kind", choices=("database", "stage6"), default="database"
    )
    backup_parser.add_argument("--output", "-o", default=None)
    backup_parser.add_argument("--overwrite", action="store_true")


def _add_stage8_arguments(sub) -> None:
    stage8 = sub.add_parser(
        "stage8",
        aliases=["patterns"],
        help="Stage 8 local pattern foundation: config, worker, budget, jobs",
    )
    stage8_sub = stage8.add_subparsers(dest="stage8_command", required=True)

    stage8_sub.add_parser(
        "config", help="Show safe Stage 8 configuration (no database/network)"
    )

    status = stage8_sub.add_parser(
        "status", help="Show analysis job counts and Budget Guard status"
    )
    status.add_argument("--json", action="store_true", dest="as_json")

    budget = stage8_sub.add_parser(
        "budget", help="Show persistent Budget Guard consumption and reserves"
    )
    budget.add_argument("--json", action="store_true", dest="as_json")
    budget.add_argument("--events", type=int_between(1, 500), default=0)

    enqueue = stage8_sub.add_parser(
        "enqueue", help="Enqueue thumbnail/metadata jobs for one stored video"
    )
    enqueue.add_argument("video_id")
    enqueue.add_argument("--variant", action="append", dest="variants", default=None)
    enqueue.add_argument("--priority", type=int, default=0)

    reconcile = stage8_sub.add_parser(
        "reconcile-thumbnails",
        help="Report (or apply) thumbnail storage reconciliation (dry-run by default)",
    )
    reconcile.add_argument("--apply", action="store_true")
    reconcile.add_argument("--min-age-seconds", type=int_between(0, 31_536_000), default=3600)

    analyze = stage8_sub.add_parser(
        "analyze", help="Enqueue a deterministic Stage 8.3 pattern-analysis job"
    )
    analyze.add_argument(
        "--as-of",
        type=timestamp_argument,
        default=None,
        help="point-in-time cutoff (ISO-8601); defaults to enqueue time",
    )

    report = stage8_sub.add_parser(
        "report", help="Show the latest completed pattern-analysis report"
    )
    report.add_argument("--json", action="store_true", dest="as_json")

    summary = stage8_sub.add_parser(
        "summary",
        help="Show a cross-video summary of confirmed patterns, observed patterns and hypotheses",
    )
    summary.add_argument("--json", action="store_true", dest="as_json")

    worker = stage8_sub.add_parser(
        "worker",
        help="Run the durable Stage 8 analysis worker (requires S8_WORKER_ENABLED=true)",
    )
    worker.add_argument("--once", action="store_true", help="process at most one job")
    worker.add_argument("--max-jobs", type=positive_int, default=None)
    worker.add_argument("--worker-id", default=None)
    worker.add_argument("--poll-interval", type=float_between(0.0, 300.0), default=None)
    worker.add_argument("--concurrency", type=int_between(1, 16), default=None)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="YouTube Discovery Engine")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("migrate", help="Apply database migrations and exit")

    discover = sub.add_parser(
        "discover", help="Run active search profiles and collect discovered videos"
    )
    _add_discover_arguments(discover)

    refresh = sub.add_parser(
        "refresh", help="Refresh tracked channels and known videos"
    )
    _add_refresh_arguments(refresh)

    channels = sub.add_parser(
        "channels", help="Refresh tracked channels only (no searches or video calls)"
    )
    channels.add_argument("--limit", type=int_between(1, 100000), default=None)

    report = sub.add_parser(
        "report", help="Show last run, growth analytics and preliminary leads (works offline)"
    )
    report.add_argument("--limit", type=positive_int, default=20)
    _add_analytics_arguments(report, include_sort=False)

    analytics = sub.add_parser(
        "analytics",
        help="Calculate and persist growth analytics, Outlier Score and Data Confidence",
    )
    analytics.add_argument("--limit", type=positive_int, default=20)
    _add_analytics_arguments(analytics, include_sort=True)

    trends = sub.add_parser(
        "trends",
        help="Discover thematic trends and inspect Trend Score details (works offline)",
    )
    trends.add_argument(
        "--trend-id",
        type=positive_int,
        default=None,
        help="show stored details for one trend without recalculating",
    )
    trends.add_argument("--as-of", type=timestamp_argument, default=None, metavar="ISO8601")
    trends.add_argument("--limit", type=positive_int, default=20)
    trends.add_argument("--status", choices=TREND_STATUSES, default=None)
    trends.add_argument("--language", default=None, help="e.g. en, ru, pt-br")
    trends.add_argument("--format", choices=FORMAT_FILTERS, default="all")
    trends.add_argument(
        "--sort",
        choices=tuple(TREND_SORT_FIELDS),
        default="score",
        help="sort trends by Trend Score or a component (NULL values last)",
    )

    opportunities = sub.add_parser(
        "opportunities",
        help="Score discovered trends with Opportunity Score and explain components (offline)",
    )
    opportunities.add_argument(
        "--opportunity-id",
        type=positive_int,
        default=None,
        help="show stored details for one opportunity without recalculating",
    )
    opportunities.add_argument("--as-of", type=timestamp_argument, default=None, metavar="ISO8601")
    opportunities.add_argument("--limit", type=positive_int, default=20)
    opportunities.add_argument("--category", choices=OPPORTUNITY_CATEGORIES, default=None)
    opportunities.add_argument(
        "--sort",
        choices=tuple(OPPORTUNITY_SORT_FIELDS),
        default="score",
        help="sort opportunities by Opportunity Score or a component (NULL values last)",
    )

    runs = sub.add_parser("runs", help="Show recent collection runs and API usage")
    runs.add_argument("--limit", type=positive_int, default=10)

    sub.add_parser(
        "monitor",
        help="Run local continuous monitoring with Telegram control and alerts",
    )

    _add_ai_arguments(sub)
    _add_stage8_arguments(sub)

    run = sub.add_parser("run", help="Run discover, refresh, analytics and report")
    _add_discover_arguments(run)
    _add_refresh_arguments(run)
    run.add_argument("--limit", type=positive_int, default=20)
    _add_analytics_arguments(run, include_sort=False)

    queries = sub.add_parser("queries", help="Manage configurable search profiles")
    queries_sub = queries.add_subparsers(dest="queries_command", required=True)

    queries_list = queries_sub.add_parser("list", help="List search profiles")
    queries_list.add_argument("--active", action="store_true")

    queries_add = queries_sub.add_parser("add", help="Add a search profile")
    queries_add.add_argument("--query", required=True)
    _add_query_value_arguments(queries_add, editing=False)
    queries_add.add_argument("--inactive", action="store_true")

    queries_edit = queries_sub.add_parser("edit", help="Edit fields of a search profile")
    queries_edit.add_argument("query_id", type=positive_int)
    queries_edit.add_argument("--query", default=argparse.SUPPRESS)
    _add_query_value_arguments(queries_edit, editing=True)

    for action, help_text in (
        ("enable", "Enable a search profile"),
        ("disable", "Disable a search profile"),
        ("delete", "Delete a search profile (run history is kept)"),
    ):
        action_parser = queries_sub.add_parser(action, help=help_text)
        action_parser.add_argument("query_id", type=positive_int)

    return parser


def _format_count(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return "n/a"


def print_run_summary(run: dict[str, object]) -> None:
    status = run.get("status")
    error_count = len(str(run.get("error") or "").splitlines()) if run.get("error") else 0
    print(
        f"Run #{run.get('id')} [{run.get('command')}] status={status}"
        + (f", errors={error_count}" if error_count else "")
    )
    print(
        "  API attempts: "
        f"search.list={run.get('search_list_calls', 0)}, "
        f"videos.list={run.get('videos_list_calls', 0)}, "
        f"channels.list={run.get('channels_list_calls', 0)}"
    )
    print(
        "  Search: "
        f"queries={run.get('search_queries_processed', 0)}, "
        f"pages={run.get('search_pages_fetched', 0)}, "
        f"unique videos found={run.get('videos_found', 0)}"
    )
    print(
        "  Results: "
        f"videos new={run.get('videos_new', 0)}, "
        f"videos updated={run.get('videos_updated', 0)}, "
        f"channels processed={run.get('channels_processed', 0)}, "
        f"items skipped={run.get('items_skipped', 0)}"
    )
    error_text = run.get("error")
    if error_text:
        print("  Errors:")
        for line in str(error_text).splitlines():
            print(f"   - {line}")


def print_report(rows: list[dict[str, object]]) -> None:
    if not rows:
        print("No videos in the database yet. Run: python main.py discover")
        return

    print("\nTOP PRELIMINARY LEADS")
    print("=" * 110)
    for i, row in enumerate(rows, 1):
        title = (row.get("title") or "").replace("\n", " ")[:62]
        channel = (row.get("channel_title") or "")[:24]
        score = row.get("score")
        score_text = f"{score:>5.1f}" if isinstance(score, (int, float)) else "  n/a"
        confidence = row.get("confidence")
        confidence_text = (
            f"{confidence * 100:>3.0f}%" if isinstance(confidence, (int, float)) else " n/a"
        )
        views = _format_count(row.get("views"))
        subs = _format_count(row.get("subs"))
        age_days = row.get("age_days")
        age_text = (
            f"{age_days:>7.2f}"
            if isinstance(age_days, (int, float)) and age_days > 0
            else "    n/a"
        )
        print(
            f"{i:>2}. Score {score_text} | confidence {confidence_text} | "
            f"{views:>13} views | {subs:>12} subs | {age_text} days"
        )
        print(f"    {title}")
        print(f"    {channel} | {row.get('url') or ''}")
        video_format = row.get("format") or "unknown"
        estimate_note = (
            " (duration heuristic, not confirmed)"
            if row.get("format_is_estimate") and video_format != "unknown"
            else ""
        )
        language = row.get("default_language") or row.get("default_audio_language") or "n/a"
        print(f"    format: {video_format}{estimate_note} | language: {language}")
        if score is None:
            notes = row.get("notes") or ()
            print(f"    Insufficient data: {'; '.join(notes)}")
    print(
        "\nNote: Score is a preliminary Stage 1 heuristic for sorting research leads, "
        "not the final Opportunity Score and not a prediction of virality or revenue."
    )


ANALYTICS_DISCLAIMER = (
    "Note: velocity is an average between observation timestamps, not a continuous "
    "measurement; views inside an interval are not assumed to be distributed uniformly. "
    "rapid_growth / accelerating / outlier are preliminary Stage 3 signals, not a final "
    "Opportunity Score."
)


def _format_float(value: object, digits: int = 2) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):,.{digits}f}"
    return "n/a"


def _format_signed(value: object, digits: int | None = None) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if digits is None:
            return f"{int(value):+,}"
        return f"{float(value):+,.{digits}f}"
    return "n/a"


def _format_timestamp(value: object) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")
    return "n/a"


def _print_analytics_row(index: int, row: dict[str, object]) -> None:
    title = str(row.get("title") or "(untitled)").replace("\n", " ")[:90]
    channel = str(row.get("channel_title") or "(unknown channel)")[:40]
    video_format = row.get("format") or "unknown"
    language = row.get("default_language") or row.get("default_audio_language") or "n/a"
    confidence = row.get("data_confidence")
    confidence_text = _format_float(confidence, 2)
    outlier_flag = row.get("outlier")
    if outlier_flag is True:
        outlier_text = "outlier"
    elif outlier_flag is False:
        outlier_text = "not outlier"
    else:
        outlier_text = "n/a"
    direction = row.get("acceleration_direction") or "unknown"
    print(f"{index:>2}. {title}")
    print(
        f"    {channel} | format: {video_format} | language: {language} | "
        f"age: {_format_float(row.get('age_days'), 2)} d | "
        f"views: {_format_count(row.get('latest_views'))} | "
        f"delta period: {_format_signed(row.get('views_delta'))} | "
        f"snapshots: {row.get('view_snapshot_count', 0)} | "
        f"last: {_format_timestamp(row.get('latest_snapshot_at'))}"
    )
    print(
        f"    velocity: {_format_float(row.get('velocity_per_hour'))}/h "
        f"(avg {_format_float(row.get('average_velocity_per_hour'))}/h, "
        f"24h {_format_float(row.get('velocity_24h'))}/h) | "
        f"acceleration: {_format_float(row.get('acceleration_per_hour2'))}/h² ({direction}) | "
        f"outlier: {_format_float(row.get('outlier_score'))} ({outlier_text}) | "
        f"confidence: {confidence_text}"
    )

    notes: list[str] = []
    labels = row.get("viral_labels") or []
    if labels:
        notes.append("signals: " + ", ".join(str(label) for label in labels))
    reasons = row.get("confidence_reasons") or []
    if reasons:
        notes.append("data reasons: " + ", ".join(str(reason) for reason in reasons))
    if row.get("acceleration_reason"):
        notes.append(f"acceleration reason: {row['acceleration_reason']}")
    if row.get("metadata_known") is False:
        notes.append("metadata: unavailable at as_of")
    if row.get("outlier_reason"):
        notes.append(f"outlier reason: {row['outlier_reason']}")
    windows = row.get("windows") or {}
    if isinstance(windows, dict):
        window_notes = []
        for label in ("1h", "6h", "24h", "7d"):
            window = windows.get(label)
            if isinstance(window, dict) and window.get("reasons"):
                window_notes.append(f"{label}=" + "/".join(str(r) for r in window["reasons"]))
        if window_notes:
            notes.append("windows: " + ", ".join(window_notes))
    if notes:
        print("    " + " | ".join(notes))


def _print_analytics_header(result: AnalyticsResult, title: str) -> None:
    print(f"\n{title} — run #{result.run_id}")
    print(
        f"  as_of={_format_timestamp(result.as_of)} | "
        f"calculated_at={_format_timestamp(result.calculated_at)} | "
        f"algorithm={result.algorithm_version}"
    )
    print(
        f"  period={result.period_days}d | min_confidence={result.min_confidence:.2f} | "
        f"analyzed={result.videos_analyzed} | insufficient={result.videos_insufficient} | "
        f"channel baselines={result.baseline_count}"
    )


def print_analytics_report(result: AnalyticsResult, args: argparse.Namespace) -> None:
    _print_analytics_header(result, "GROWTH ANALYTICS")
    if not result.rows:
        print("  No videos available for analytics.")
        return
    filtered = filter_rows(
        result.rows,
        format_filter=args.format,
        language=args.language,
    )
    sections = (
        ("FASTEST GROWING VIDEOS (rapid growth)", "rapid_growth", "velocity", False),
        ("VIDEOS WITH GROWING ACCELERATION", "accelerating", "acceleration", False),
        ("OUTLIER PUBLICATIONS VS CHANNEL", "outlier", "outlier", False),
        ("INSUFFICIENT HISTORY / LOW CONFIDENCE", "insufficient_data", "confidence", True),
    )
    for title, flag, sort_by, ascending in sections:
        rows = select_section(
            filtered,
            flag=flag,
            sort_by=sort_by,
            limit=args.limit,
            ascending=ascending,
        )
        print(f"\n{title} ({len(rows)})")
        if not rows:
            print("  None.")
            continue
        for index, row in enumerate(rows, 1):
            _print_analytics_row(index, row)
    print(f"\n{ANALYTICS_DISCLAIMER}")


def print_analytics_ranking(result: AnalyticsResult, args: argparse.Namespace) -> None:
    _print_analytics_header(result, "ANALYTICS RANKING")
    if not result.rows:
        print("  No videos available for analytics.")
        return
    selected = select_ranked(
        result.rows,
        format_filter=args.format,
        language=args.language,
        min_confidence=args.min_confidence,
        sort_by=args.sort,
        limit=args.limit,
    )
    print(
        f"  sort={args.sort} | format={args.format} | language={args.language or 'any'} | "
        f"showing={len(selected)}"
    )
    if not selected:
        print("  No videos match the filters.")
        return
    print("=" * 110)
    for index, row in enumerate(selected, 1):
        _print_analytics_row(index, row)
    print(f"\n{ANALYTICS_DISCLAIMER}")


def _calculate_analytics(
    repository: Repository,
    args: argparse.Namespace,
    *,
    as_of: datetime | None = None,
) -> AnalyticsResult:
    config = AnalyticsConfig(
        period_days=args.period_days,
        min_confidence=args.min_confidence,
    )
    return AnalyticsEngine(repository).calculate(as_of=as_of, config=config)


def _format_percent(value: object, signed: bool = True) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value) * 100:+.1f}%" if signed else f"{float(value) * 100:.1f}%"
    return "n/a"


def _format_flag(value: object) -> str:
    if value is True:
        return "yes"
    if value is False:
        return "no"
    return "n/a"


def _print_trends_header(result: TrendResult) -> None:
    reused = " (reused existing calculation)" if result.reused_existing else ""
    print(f"\nTRENDS — run #{result.run_id}{reused}")
    print(
        f"  as_of={_format_timestamp(result.as_of)} | "
        f"calculated_at={_format_timestamp(result.calculated_at)} | "
        f"algorithm={result.algorithm_version} | analytics_run=#{result.analytics_run_id}"
    )
    print(
        f"  discovered={result.trends_count} | grouped videos={result.videos_grouped}/"
        f"{result.videos_in_scope} | with historical metadata="
        f"{result.videos_with_historical_metadata} | video snapshot refs="
        f"{len(result.snapshot_ids)} | metadata snapshot refs="
        f"{len(result.metadata_snapshot_ids)}"
    )
    print(
        "  parameters: primary_window="
        f"{(result.parameters.get('primary_window') or '7d')} | lookback_days="
        f"{result.parameters.get('lookback_days')} | min_videos="
        f"{result.parameters.get('min_videos_per_trend')} | min_channels="
        f"{result.parameters.get('min_channels_per_trend')}"
    )
    limitations = result.limitations or {}
    counts = ", ".join(
        f"{key}={value}"
        for key, value in limitations.items()
        if key != "notes" and not isinstance(value, (list, dict))
    )
    if counts:
        print(f"  limitations: {counts}")


def _print_trend_list_row(index: int, row: dict[str, object], result: TrendResult) -> None:
    score = row.get("trend_score")
    score_text = f"{float(score):6.2f}" if isinstance(score, (int, float)) else "   n/a"
    label = str(row.get("label") or "(unlabelled)")
    print(f"{index:>2}. Score {score_text} | {row.get('status'):<16} | {label}")
    print(
        f"    {(result.parameters.get('primary_window') or '7d')}: videos="
        f"{row.get('videos_count', 0)} (total {row.get('total_videos', 0)}) | "
        f"channels={row.get('channels_count', 0)} (total {row.get('total_channels', 0)}) | "
        f"new channels={row.get('new_channels_count', 0)} | publication growth="
        f"{_format_signed(row.get('publication_growth'))} "
        f"({_format_percent(row.get('publication_growth_ratio'))})"
    )
    print(
        f"    median views/day={_format_float(row.get('median_views_per_day'))} "
        f"(change {_format_signed(row.get('median_views_per_day_change'), 2)}) | "
        f"median velocity/h={_format_float(row.get('median_velocity_per_hour'))} "
        f"(change {_format_signed(row.get('median_velocity_change'), 2)}) | "
        f"publication rate={_format_float(row.get('publication_rate_per_day'))}/day "
        f"({_format_percent(row.get('publication_rate_change_ratio'))})"
    )
    print(
        f"    channel growth={_format_signed(row.get('channel_growth'))} "
        f"({_format_percent(row.get('channel_growth_ratio'))}) | high velocity="
        f"{row.get('high_velocity_count', 0)} | high acceleration="
        f"{row.get('high_acceleration_count', 0)} | outlier density="
        f"{_format_float(row.get('outlier_density'), 3)} | "
        f"confidence score={_format_float(row.get('data_confidence_score'), 1)}"
    )


def print_trends_list(result: TrendResult, args: argparse.Namespace) -> None:
    _print_trends_header(result)
    selected = select_trends(
        result.rows,
        status=args.status,
        language=args.language,
        format_filter=args.format,
        sort_by=args.sort,
        limit=args.limit,
    )
    print(
        f"  sort={args.sort} | status={args.status or 'any'} | format={args.format} | "
        f"language={args.language or 'any'} | showing={len(selected)}"
    )
    if not result.rows:
        print("  No thematic trends discovered at this cutoff.")
    elif not selected:
        print("  No trends match the filters.")
    else:
        print("=" * 110)
        for index, row in enumerate(selected, 1):
            _print_trend_list_row(index, row, result)
        print(
            "\nNote: groups reflect metadata similarity (title/tags/category/format), not "
            "video content similarity. Trend Score is a separate Stage 4 score, not an "
            "Opportunity Score. Use --trend-id ID for videos, channels and explanation."
        )


def _print_window_summary(label: str, window: dict[str, object]) -> None:
    current = window.get("current") or {}
    previous = window.get("previous") or {}
    print(
        f"    {label}: current videos={current.get('videos', 0)}, "
        f"previous={previous.get('videos', 0)}, growth={_format_signed(window.get('publication_growth'))} "
        f"({_format_percent(window.get('publication_growth_ratio'))}) | "
        f"median views/day current={_format_float(current.get('median_views_per_day'))}, "
        f"previous={_format_float(previous.get('median_views_per_day'))} | "
        f"median velocity/h current={_format_float(current.get('median_velocity_per_hour'))}, "
        f"previous={_format_float(previous.get('median_velocity_per_hour'))}"
    )
    print(
        f"          channels={current.get('channels', 0)}, new channels={current.get('new_channels', 0)}, "
        f"high velocity={current.get('high_velocity_videos', 0)}, high acceleration="
        f"{current.get('high_acceleration_videos', 0)}, outlier density="
        f"{_format_float(current.get('outlier_density'), 3)} | formats="
        f"{current.get('format_distribution') or {}} | languages="
        f"{current.get('language_distribution') or {}}"
    )


def print_trend_detail(detail: dict[str, object]) -> None:
    label = str(detail.get("label") or "(unlabelled)")
    score = detail.get("trend_score")
    score_text = f"{float(score):.2f}/100" if isinstance(score, (int, float)) else "n/a"
    print(f"\nTREND #{detail.get('trend_id')} — {label}")
    print(
        f"  status={detail.get('status')} | trend_score={score_text} | "
        f"run=#{detail.get('run_id')} | as_of={_format_timestamp(detail.get('as_of'))} | "
        f"calculated_at={_format_timestamp(detail.get('calculated_at'))} | "
        f"algorithm={detail.get('algorithm_version')}"
    )
    print(
        f"  signature terms: {', '.join(detail.get('signature_terms') or []) or 'n/a'} | "
        f"primary: videos={detail.get('videos_count', 0)} (total {detail.get('total_videos', 0)}), "
        f"channels={detail.get('channels_count', 0)} (total {detail.get('total_channels', 0)}), "
        f"new channels={detail.get('new_channels_count', 0)}"
    )
    print(
        f"  publication growth={_format_signed(detail.get('publication_growth'))} "
        f"({_format_percent(detail.get('publication_growth_ratio'))}) | publication rate="
        f"{_format_float(detail.get('publication_rate_per_day'))}/day | channel growth="
        f"{_format_signed(detail.get('channel_growth'))} | median views/day="
        f"{_format_float(detail.get('median_views_per_day'))} | median velocity/h="
        f"{_format_float(detail.get('median_velocity_per_hour'))}"
    )
    print(
        f"  high velocity={detail.get('high_velocity_count', 0)} | high acceleration="
        f"{detail.get('high_acceleration_count', 0)} | outlier density="
        f"{_format_float(detail.get('outlier_density'), 3)}"
    )
    limitations = detail.get("limitations") or []
    if limitations:
        print(f"  trend limitations: {', '.join(str(item) for item in limitations)}")

    explanation = detail.get("explanation") or {}
    if isinstance(explanation, dict):
        print(f"  Trend Score summary: {explanation.get('summary', 'n/a')}")
        print(f"  method: {explanation.get('method', 'n/a')}")
        components = explanation.get("components") or {}
        print("  Components (score 0-100 | declared weight | used weight | basis):")
        for name in (
            "content_growth",
            "view_growth",
            "channel_spread",
            "outlier_density",
            "recency",
            "data_confidence",
        ):
            component = components.get(name) if isinstance(components, dict) else None
            if not isinstance(component, dict):
                continue
            print(
                f"    {name:<18} score={_format_float(component.get('score'), 2):>7} | "
                f"declared={_format_float(component.get('weight_declared'), 4)} | "
                f"used={_format_float(component.get('weight_used'), 4)} | "
                f"basis={component.get('basis', 'n/a')}"
            )
        missing = explanation.get("missing_components") or []
        if missing:
            print(f"  Missing components (omitted, weights renormalized): {', '.join(str(m) for m in missing)}")

    windows = detail.get("windows") or {}
    if isinstance(windows, dict) and windows:
        print("  Windows (current vs previous equal window):")
        for label_window in ("24h", "7d", "30d"):
            window = windows.get(label_window)
            if isinstance(window, dict):
                _print_window_summary(label_window, window)

    videos = detail.get("videos") or []
    print(f"  Videos ({len(videos)}):")
    for index, video in enumerate(videos, 1):
        title = str(video.get("title") or "(title unknown)").replace("\n", " ")[:80]
        print(
            f"   {index:>2}. [{video.get('format') or 'unknown'}/"
            f"{video.get('default_language') or video.get('default_audio_language') or 'n/a'}] "
            f"{title}"
        )
        print(
            f"       video={video.get('video_id')} | channel={video.get('channel_id')} | "
            f"published={_format_timestamp(video.get('published_at'))} | views="
            f"{_format_count(video.get('latest_views'))} | views/day="
            f"{_format_float(video.get('views_per_day'))} | velocity/h="
            f"{_format_float(video.get('velocity_per_hour'))} | acceleration/h²="
            f"{_format_float(video.get('acceleration_per_hour2'))} "
            f"({video.get('acceleration_direction') or 'unknown'}) | outlier="
            f"{_format_flag(video.get('outlier'))} | confidence="
            f"{_format_float(video.get('data_confidence'), 2)}"
        )
        print(
            f"       matched keywords={video.get('matched_keywords') or []} | tags="
            f"{video.get('matched_tags') or []} | signals={video.get('matched_signals') or []} | "
            f"similarity={_format_float(video.get('similarity_score'), 2)}"
        )

    channels = detail.get("channel_list") or []
    print(f"  Channels ({len(channels)}):")
    for channel in channels:
        print(
            f"    {channel.get('channel_id')} — total videos="
            f"{channel.get('total_videos', 0)}, current window="
            f"{channel.get('current_window_videos', 0)}"
        )

    history = detail.get("score_history") or []
    print(f"  Trend Score history for the same signature ({len(history)}):")
    for item in history:
        print(
            f"    as_of={_format_timestamp(item.get('as_of'))} | "
            f"score={_format_float(item.get('trend_score'), 2)} | "
            f"status={item.get('status')} | trend=#{item.get('trend_id')} | run=#{item.get('run_id')}"
        )


def _format_score(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.2f}"
    return "n/a"


def _print_opportunities_header(result: OpportunityResult) -> None:
    reused = " (reused existing calculation)" if result.reused_existing else ""
    print(f"\nOPPORTUNITIES — run #{result.run_id}{reused}")
    print(
        f"  as_of={_format_timestamp(result.as_of)} | "
        f"calculated_at={_format_timestamp(result.calculated_at)} | "
        f"algorithm={result.algorithm_version} | trend_run=#{result.trend_run_id} | "
        f"analytics_run=#{result.analytics_run_id}"
    )
    print(
        f"  trends_evaluated={result.trends_evaluated} | "
        f"opportunities={result.opportunities_count} | "
        f"video snapshot refs={len(result.snapshot_ids)} | "
        f"metadata snapshot refs={len(result.metadata_snapshot_ids)} | "
        f"channel snapshot refs={len(result.channel_snapshot_ids)} | "
        f"channel metadata snapshot refs={len(result.channel_metadata_snapshot_ids)}"
    )


def _print_opportunity_list_row(index: int, row: dict[str, object]) -> None:
    label = str(row.get("label") or "(unlabelled)")
    explanation = row.get("explanation") or {}
    explanation = explanation if isinstance(explanation, dict) else {}
    potential_confirmed = explanation.get("potential_score_is_confirmed", True) is not False
    potential_suffix = "" if potential_confirmed else " (unconfirmed)"
    print(
        f"{index:>2}. Opportunity {_format_score(row.get('opportunity_score'))}/100 | "
        f"{str(row.get('category') or 'insufficient_data'):<16} | "
        f"Potential {_format_score(row.get('potential_score'))}/100{potential_suffix} | "
        f"Evidence Confidence {_format_score(row.get('evidence_confidence'))}/100 | {label}"
    )
    components = row.get("components") or {}
    if isinstance(components, dict):
        print(
            "    components: "
            + " | ".join(
                f"{name}={_format_score(components.get(name))}"
                for name in (
                    "trend_momentum",
                    "competition_level",
                    "newcomer_success",
                    "entry_accessibility",
                    "market_stability",
                    "data_confidence",
                )
            )
        )
    explanation = row.get("explanation") or {}
    if isinstance(explanation, dict):
        positive = explanation.get("positive_signals") or []
        negative = explanation.get("negative_signals") or []
        unavailable = explanation.get("unavailable_signals") or []
        missing = explanation.get("missing_components") or []
        if positive:
            print("    positive: " + ", ".join(str(item) for item in positive))
        if negative:
            print("    negative: " + ", ".join(str(item) for item in negative))
        if unavailable:
            print("    unavailable: " + ", ".join(str(item) for item in unavailable))
        if missing:
            print("    missing components (omitted, weights renormalized): " + ", ".join(str(m) for m in missing))
    limitations = row.get("limitations") or []
    if limitations:
        print("    limitations: " + ", ".join(str(item) for item in limitations))


def print_opportunities_list(result: OpportunityResult, args: argparse.Namespace) -> None:
    _print_opportunities_header(result)
    selected = select_opportunities(
        result.rows,
        category=args.category,
        sort_by=args.sort,
        limit=args.limit,
    )
    print(
        f"  sort={args.sort} | category={args.category or 'any'} | showing={len(selected)}"
    )
    if not result.rows:
        print("  No thematic trends discovered at this cutoff; no opportunities to score.")
    elif not selected:
        print("  No opportunities match the filters.")
    else:
        print("=" * 110)
        for index, row in enumerate(selected, 1):
            _print_opportunity_list_row(index, row)
    print(
        "\nNote: Potential Score reflects available signals; Evidence Confidence reflects data "
        "quality and can cap/downgrade the final Opportunity Score. Missing data is not zero. "
        "Opportunity Score is not a forecast or revenue guarantee. Use --opportunity-id ID "
        "for full component, competition and newcomer analysis."
    )


def _print_signal_list(title: str, items: object) -> None:
    if isinstance(items, list) and items:
        print(f"  {title}:")
        for item in items:
            print(f"    - {item}")


def _print_competition_detail(competition: dict[str, object]) -> None:
    print("  Competition Analysis:")
    print(
        f"    channels={competition.get('channel_count', 0)} "
        f"(independent authors={competition.get('independent_authors', 0)}) | "
        f"videos={competition.get('video_count', 0)} | "
        f"videos with period views={competition.get('period_views_known_videos', 0)} "
        f"(window={competition.get('views_window_days', 'n/a')}d) | "
        f"total period views={_format_float(competition.get('total_period_views'), 2)} | "
        f"small channels={competition.get('small_channels_count', 0)} | "
        f"verified new={competition.get('verified_new_channels_count', 0)} | "
        f"recently observed={competition.get('recently_observed_channels_count', 0)}"
    )
    print(
        f"    top-3 publication share={_format_percent(competition.get('top3_publication_share'), signed=False)} | "
        f"top-3 period view share={_format_percent(competition.get('top3_views_share'), signed=False)} | "
        f"HHI period views={_format_float(competition.get('hhi_views'), 4)} | "
        f"HHI normalized={_format_float(competition.get('hhi_views_normalized'), 4)} | "
        f"effective channels by views={_format_float(competition.get('effective_channels_by_views'), 2)}"
    )
    print(
        f"    median lifetime views/video={_format_float(competition.get('median_views_per_video'), 2)} "
        f"(diagnostic only) | median period views/video="
        f"{_format_float(competition.get('median_period_views_per_video'), 2)} | "
        f"period views methods={competition.get('period_views_method_counts') or {}}"
    )
    dynamics = competition.get("new_participants_dynamics") or {}
    if isinstance(dynamics, dict):
        print(
            f"    new participants: current channels={dynamics.get('current_window_channels', 0)} "
            f"(new={dynamics.get('new_channels_current_window', 0)}), "
            f"previous={dynamics.get('previous_window_channels', 0)} "
            f"(new={dynamics.get('new_channels_previous_window', 0)}), "
            f"publication rate/day={_format_float(dynamics.get('publication_rate_per_day'), 3)} "
            f"(change {_format_percent(dynamics.get('publication_rate_change_ratio'))})"
        )
    print(
        f"    competition pressure={_format_float(competition.get('competition_pressure'), 2)} "
        f"| component score (100 - pressure)={_format_float(competition.get('competition_level_score'), 2)}"
    )
    channels = competition.get("channels") or []
    if isinstance(channels, list) and channels:
        print("    Channel distribution:")
        for item in channels[:10]:
            if not isinstance(item, dict):
                continue
            print(
                f"      {item.get('channel_id')} [{item.get('channel_category') or 'unknown'}] "
                f"videos={item.get('videos', 0)} | period views="
                f"{_format_float(item.get('period_views'), 2)} "
                f"(share {_format_percent(item.get('view_share'), signed=False)}) | "
                f"lifetime views={_format_count(item.get('lifetime_known_views'))} (diagnostic) | "
                f"subscribers={_format_count(item.get('subscriber_count'))} | "
                f"channel snapshot at={item.get('channel_snapshot_at') or 'n/a'}"
            )


def _print_newcomer_detail(newcomer: dict[str, object]) -> None:
    print("  Newcomer Analysis (categories are mutually exclusive and never merged):")
    categories = newcomer.get("categories") or {}
    if isinstance(categories, dict):
        for category in NEWCOMER_CATEGORIES:
            item = categories.get(category)
            if not isinstance(item, dict):
                continue
            print(
                f"    {category:<17} channels={item.get('channels', 0)} | videos={item.get('videos', 0)} | "
                f"median views={_format_float(item.get('median_views'), 2)} | "
                f"outliers={item.get('outlier_videos', 0)}/{item.get('outlier_evaluable_videos', 0)} "
                f"(rate {_format_percent(item.get('outlier_rate'), signed=False)}) | "
                f"successful channels={item.get('successful_channels', 0)} "
                f"(share {_format_percent(item.get('successful_channel_share'), signed=False)}) | "
                f"repeat success={item.get('repeat_success_channels', 0)} | "
                f"views/day dynamics={_format_percent(item.get('views_dynamics_ratio'))}"
            )
    classifications = newcomer.get("classifications") or {}
    if isinstance(classifications, dict) and classifications:
        print("    Channel classification:")
        for channel_id, item in sorted(classifications.items()):
            if not isinstance(item, dict):
                continue
            print(
                f"      {channel_id}: {item.get('category')} | videos={item.get('videos_in_trend', 0)} | "
                f"channel age={_format_float(item.get('channel_age_days'), 1)} d | "
                f"subscribers={_format_count(item.get('subscriber_count'))} "
                f"(threshold {item.get('small_channel_threshold')}) | "
                f"first observed={item.get('first_observed_at') or 'n/a'} | "
                f"reasons={', '.join(item.get('reasons') or []) or 'n/a'}"
            )
    limitations = newcomer.get("limitations") or []
    if limitations:
        print("    newcomer limitations: " + ", ".join(str(item) for item in limitations))


def _print_entry_detail(entry: dict[str, object]) -> None:
    print("  Entry Accessibility (observable metadata only):")
    formats = entry.get("format_distribution") or {}
    print(
        f"    formats={formats} | shorts share={_format_percent(entry.get('shorts_share'), signed=False)} | "
        f"long-form share={_format_percent(entry.get('long_form_share'), signed=False)} | "
        f"median duration={_format_float(entry.get('median_duration_seconds'), 0)} s | "
        f"publication rate={_format_float(entry.get('publication_rate_per_day'), 3)}/day | "
        f"successful small/new channels={entry.get('successful_small_or_new_channels', 0)}"
    )
    print(
        f"    production_complexity={entry.get('production_complexity', 'unknown')} — "
        f"{entry.get('production_complexity_note', 'not inferred')}"
    )
    subscores = entry.get("subscores") or {}
    if isinstance(subscores, dict):
        print(
            "    subscores: "
            + " | ".join(f"{name}={_format_score(value)}" for name, value in subscores.items())
        )


def _print_stability_detail(stability: dict[str, object]) -> None:
    print("  Market Stability (current vs previous equal windows):")
    windows = stability.get("windows") or {}
    if isinstance(windows, dict):
        for label in ("24h", "7d", "30d"):
            window = windows.get(label)
            if not isinstance(window, dict):
                continue
            print(
                f"    {label}: publications {window.get('current_publications', 0)} vs "
                f"{window.get('previous_publications', 0)} "
                f"({_format_percent(window.get('publication_growth_ratio'))}), "
                f"median views/day {_format_float(window.get('current_median_views_per_day'), 2)} vs "
                f"{_format_float(window.get('previous_median_views_per_day'), 2)} "
                f"({_format_percent(window.get('views_change_ratio'))}), "
                f"velocity change={_format_percent(window.get('velocity_change_ratio'))}, "
                f"direction={window.get('direction') or 'unknown'}"
            )
    retention = stability.get("retention_30d") or {}
    print(
        f"    directions={stability.get('window_directions')} | "
        f"30d publication retention={_format_percent(retention.get('publication_retention'), signed=False)} | "
        f"30d views retention={_format_percent(retention.get('views_retention'), signed=False)} | "
        f"fade risk={_format_percent(stability.get('fade_risk'), signed=False)} | "
        f"previous-window activity={stability.get('previous_window_activity', 0)}"
    )
    subscores = stability.get("subscores") or {}
    if isinstance(subscores, dict):
        print(
            "    subscores: "
            + " | ".join(f"{name}={_format_score(value)}" for name, value in subscores.items())
        )


def _print_confidence_detail(confidence: dict[str, object]) -> None:
    print("  Data Confidence / Evidence Confidence:")
    print(
        f"    score={_format_float(confidence.get('confidence_score'), 4)} "
        f"({_format_score(100.0 * float(confidence.get('confidence_score') or 0.0))}/100) | "
        f"raw={_format_float(confidence.get('raw_score'), 4)} | cap={_format_float(confidence.get('cap'), 4)} | "
        f"reasons={', '.join(str(item) for item in (confidence.get('reasons') or [])) or 'none'}"
    )
    components = confidence.get("components") or {}
    if isinstance(components, dict):
        print(
            "    components: "
            + " | ".join(f"{name}={_format_float(value, 4)}" for name, value in components.items())
        )
    inputs = confidence.get("inputs") or {}
    if isinstance(inputs, dict):
        print(
            f"    observations: total={inputs.get('total_view_observations', 0)} | "
            f"videos with >=2 view snapshots={inputs.get('videos_with_two_view_observations', 0)} | "
            f"latest age={_format_float(inputs.get('latest_snapshot_age_hours'), 2)} h | "
            f"channels={inputs.get('channels', 0)} | "
            f"channel snapshot coverage={_format_percent(inputs.get('channel_snapshot_coverage'), signed=False)} | "
            f"channel creation date coverage={_format_percent(inputs.get('channel_creation_date_coverage'), signed=False)}"
        )


def print_opportunity_detail(detail: dict[str, object]) -> None:
    label = str(detail.get("label") or "(unlabelled)")
    explanation = detail.get("explanation") or {}
    explanation = explanation if isinstance(explanation, dict) else {}
    potential_confirmed = explanation.get("potential_score_is_confirmed", True) is not False
    potential_suffix = "" if potential_confirmed else " (unconfirmed)"
    print(f"\nOPPORTUNITY #{detail.get('opportunity_id')} — {label}")
    print(
        f"  category={detail.get('category')} | "
        f"Opportunity Score={_format_score(detail.get('opportunity_score'))}/100 | "
        f"Potential Score={_format_score(detail.get('potential_score'))}/100{potential_suffix} | "
        f"Evidence Confidence={_format_score(detail.get('evidence_confidence'))}/100"
    )
    print(
        f"  run=#{detail.get('run_id')} | as_of={_format_timestamp(detail.get('as_of'))} | "
        f"calculated_at={_format_timestamp(detail.get('calculated_at'))} | "
        f"algorithm={detail.get('algorithm_version')} | trend_id={detail.get('trend_id')} | "
        f"trend_key={detail.get('trend_key')} | trend_score={_format_score(detail.get('trend_score'))}"
    )
    print(
        f"  provenance: trend_run_id={detail.get('trend_run_id')} | "
        f"analytics_run_id={detail.get('analytics_run_id')} | "
        f"trend_ids={detail.get('trend_ids') or []} | "
        f"snapshot_ids={detail.get('snapshot_ids') or []} | "
        f"metadata_snapshot_ids={detail.get('metadata_snapshot_ids') or []} | "
        f"channel_snapshot_ids={detail.get('channel_snapshot_ids') or []} | "
        f"channel_metadata_snapshot_ids={detail.get('channel_metadata_snapshot_ids') or []}"
    )

    if explanation:
        print(f"  summary: {explanation.get('summary', 'n/a')}")
        print(f"  method: {explanation.get('method', 'n/a')}")
        print(
            f"  potential_score_is_confirmed={explanation.get('potential_score_is_confirmed')} | "
            f"potential_score_status={explanation.get('potential_score_status')}"
        )
        _print_signal_list("Positive signals", explanation.get("positive_signals"))
        _print_signal_list("Negative signals", explanation.get("negative_signals"))
        _print_signal_list("Unavailable signals", explanation.get("unavailable_signals"))
        missing = explanation.get("missing_components") or []
        if missing:
            reasons = explanation.get("missing_reasons") or {}
            print(
                "  Missing components (omitted, weights renormalized): "
                + ", ".join(
                    f"{name} ({reasons.get(name, 'n/a')})" for name in missing
                )
            )
        print("  Components (score 0-100 | declared weight | used weight | weighted points | basis):")
        components = explanation.get("components") or {}
        if isinstance(components, dict):
            for name in (
                "trend_momentum",
                "competition_level",
                "newcomer_success",
                "entry_accessibility",
                "market_stability",
                "data_confidence",
            ):
                component = components.get(name)
                if not isinstance(component, dict):
                    continue
                print(
                    f"    {name:<20} score={_format_score(component.get('score')):>7} | "
                    f"declared={_format_float(component.get('weight_declared'), 4)} | "
                    f"used={_format_float(component.get('weight_used'), 4)} | "
                    f"points={_format_float(component.get('weighted_points'), 4)} | "
                    f"basis={component.get('basis', 'n/a')}"
                    + (
                        f" | missing={component.get('missing_reason')}"
                        if component.get("missing_reason")
                        else ""
                    )
                )
        print(
            f"  weights_declared={explanation.get('weights_declared')} | "
            f"weights_used={explanation.get('weights_used')}"
        )
        print(
            f"  potential_weights_used={explanation.get('potential_weights_used')} | "
            f"raw_blended_score={_format_score(explanation.get('raw_blended_score'))} | "
            f"confidence_cap={_format_score(explanation.get('confidence_cap'))} | "
            f"confidence_cap_applied={explanation.get('confidence_cap_applied')}"
        )
        print(
            f"  component_weight_coverage={_format_float(explanation.get('component_weight_coverage'), 4)} | "
            f"coverage_cap={_format_score(explanation.get('coverage_cap'))} | "
            f"coverage_cap_applied={explanation.get('coverage_cap_applied')}"
        )

    raw_metrics = detail.get("raw_metrics") or {}
    if isinstance(raw_metrics, dict):
        competition = raw_metrics.get("competition_analysis") or {}
        newcomer = raw_metrics.get("newcomer_analysis") or {}
        entry = raw_metrics.get("entry_accessibility") or {}
        stability = raw_metrics.get("market_stability") or {}
        confidence = raw_metrics.get("data_confidence") or {}
        if isinstance(competition, dict) and competition:
            _print_competition_detail(competition)
        if isinstance(newcomer, dict) and newcomer:
            _print_newcomer_detail(newcomer)
        if isinstance(entry, dict) and entry:
            _print_entry_detail(entry)
        if isinstance(stability, dict) and stability:
            _print_stability_detail(stability)
        if isinstance(confidence, dict) and confidence:
            _print_confidence_detail(confidence)

    limitations = detail.get("limitations") or []
    if limitations:
        print(f"  Limitations / reasons ({len(limitations)}):")
        for item in limitations:
            print(f"    - {item}")

    history = detail.get("score_history") or []
    print(f"  Opportunity Score history for the same trend_key ({len(history)}):")
    for item in history:
        print(
            f"    as_of={_format_timestamp(item.get('as_of'))} | "
            f"score={_format_score(item.get('opportunity_score'))} | "
            f"potential={_format_score(item.get('potential_score'))} | "
            f"confidence={_format_score(item.get('evidence_confidence'))} | "
            f"category={item.get('category')} | opportunity=#{item.get('opportunity_id')} | "
            f"run=#{item.get('opportunity_run_id')}"
        )


AI_COMMAND_ALIASES = {
    "trend": {"trend", "analyze-trend"},
    "opportunity": {"opportunity", "analyze-opportunity"},
    "top": {"top", "analyze-top", "portfolio"},
    "concepts": {"concepts", "generate-concepts"},
    "regenerate-concepts": {"regenerate-concepts", "regenerate"},
    "history": {"history", "analyses"},
    "list-concepts": {"list-concepts", "concepts-list"},
    "budget": {"budget", "budget-status"},
    "usage": {"usage", "ai-usage"},
    "export": {"export"},
    "config": {"config", "check-config"},
    "provider": {"provider", "provider-check", "check-provider"},
    "backup": {"backup"},
}


def _ai_command_key(value: str | None) -> str | None:
    if value is None:
        return None
    for key, aliases in AI_COMMAND_ALIASES.items():
        if value in aliases:
            return key
    return value


def _format_ai_confidence(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.4f}"
    return "NULL"


def print_ai_outcome(outcome, *, reused_label: bool = True) -> None:
    result = outcome.result
    model_metadata = result.model_metadata or {}
    llm_used = bool(outcome.llm_used or model_metadata.get("llm_used"))
    llm_requested = bool(model_metadata.get("llm_requested", False))
    if llm_used:
        mode_line = (
            f"Mode: hybrid (LLM used: provider={outcome.provider}, model={outcome.model})"
        )
    elif llm_requested:
        mode_line = (
            "Mode: deterministic (LLM was requested but not used; deterministic fallback)"
        )
    else:
        mode_line = "Mode: deterministic (AI disabled; no LLM was used)"
    print("=" * 100)
    print(
        f"AI ANALYST RUN #{outcome.run_id} attempt={outcome.attempt} "
        f"analysis=#{outcome.analysis_row_id}"
    )
    print(f"  {mode_line}")
    if reused_label and outcome.reused_existing:
        print("  Cache: reused saved analysis without repeating analysis/LLM calls")
    print(
        f"  Target: {result.target.type} #{result.target.id} "
        f"({result.target.key}) label={result.target.label or 'n/a'}"
    )
    print(
        f"  as_of={_format_timestamp(result.as_of)} | "
        f"calculated_at={_format_timestamp(result.calculated_at)} | "
        f"status={result.status} | algorithm={result.provenance.get('algorithm_version', 'n/a')}"
    )
    print(
        f"  analysis_id={result.analysis_id} | "
        f"evidence_fingerprint={result.evidence_fingerprint[:16]}..."
    )
    confidence = result.confidence
    print(
        f"  Confidence: evidence={_format_ai_confidence(confidence.evidence_confidence.value)} "
        f"({confidence.evidence_confidence.qualitative or 'n/a'}), "
        f"pattern_support={_format_ai_confidence(confidence.pattern_support.value)} "
        f"({confidence.pattern_support.qualitative or 'n/a'}), "
        f"grounding={_format_ai_confidence(confidence.grounding_validity.value)} "
        f"(verified={confidence.grounding_validity.verified_claims}, "
        f"unverified={confidence.grounding_validity.unverified_claims}, "
        f"invalid={confidence.grounding_validity.invalid_claims}), "
        f"summary={confidence.summary_qualitative}"
    )
    if outcome.ai_errors:
        print("  AI notes/errors:")
        for item in outcome.ai_errors:
            print(f"    - {item}")
    print("\nSUMMARY")
    print(f"  {result.summary}")
    print(f"\nOBSERVED FACTS ({len(result.observed_facts)})")
    if not result.observed_facts:
        print("  None.")
    for claim in result.observed_facts:
        print(
            f"  - {claim.claim_id} [{claim.grounding_status}]: {claim.statement}"
        )
        print(f"    evidence: {', '.join(claim.evidence_ids) or 'none'}")
    print(f"\nSTATISTICAL PATTERNS ({len(result.statistical_patterns)})")
    if not result.statistical_patterns:
        print("  None.")
    for pattern in result.statistical_patterns:
        support = (
            f"{pattern.pattern_support:.4f}"
            if pattern.pattern_support is not None
            else "NULL"
        )
        print(
            f"  - {pattern.pattern_id} [{pattern.status}; support={support}; "
            f"n={pattern.n}, k={pattern.k}, channels={pattern.supporting_channels}]: "
            f"{pattern.description}"
        )
    print(f"\nHYPOTHESES ({len(result.hypotheses)}) — unverified explanations")
    if not result.hypotheses:
        print("  None.")
    for hypothesis in result.hypotheses:
        conf = (
            f"{hypothesis.hypothesis_confidence:.4f}"
            if hypothesis.hypothesis_confidence is not None
            else "NULL"
        )
        print(
            f"  - {hypothesis.claim_id} [{hypothesis.grounding_status}; "
            f"confidence={conf}]: {hypothesis.statement}"
        )
        if hypothesis.alternative_explanations:
            print(
                "    alternatives: "
                + "; ".join(hypothesis.alternative_explanations)
            )
    print(f"\nRECOMMENDATIONS ({len(result.recommendations)})")
    if not result.recommendations:
        print("  None.")
    for recommendation in result.recommendations:
        print(
            f"  - {recommendation.claim_id} [{recommendation.grounding_status}]: "
            f"{recommendation.statement}"
        )
    print(f"\nCONCEPTS ({len(outcome.concepts)})")
    if not outcome.concepts:
        print("  None.")
    for index, concept in enumerate(outcome.concepts, 1):
        priority = concept.priority_components
        warning = concept.similarity_warning
        print(f"  {index}. {concept.name} [{concept.concept_key}]")
        print(
            f"     format: {concept.format_description}"
        )
        print(
            f"     audience_hypothesis: "
            f"{concept.target_audience.segment if concept.target_audience else 'n/a'} "
            f"(status={concept.target_audience.status if concept.target_audience else 'n/a'})"
        )
        print(
            f"     production_method: status={concept.production_method.status}; "
            f"content_dependencies={concept.content_dependencies}"
        )
        if priority is not None:
            print(
                f"     priority: category={priority.priority_category}, "
                f"score={_format_ai_confidence(priority.priority_score)}, "
                f"confidence={_format_ai_confidence(priority.priority_confidence)}, "
                f"coverage={_format_ai_confidence(priority.criterion_coverage)}, "
                f"audience_fit={_format_ai_confidence(priority.audience_fit)}"
            )
        if warning is not None:
            print(
                f"     similarity_warning: flagged={warning.flagged}, "
                f"requires_manual_review={warning.requires_manual_review}, "
                f"matches={len(warning.matches)}, corpus_size={warning.corpus_size}"
            )
    print(f"\nLIMITATIONS ({len(result.limitations)})")
    for item in result.limitations:
        print(f"  - {item}")
    token_usage = outcome.token_usage or model_metadata.get("token_usage") or {}
    if token_usage and (
        token_usage.get("requests")
        or token_usage.get("input_tokens")
        or token_usage.get("output_tokens")
    ):
        print(
            "\nTOKEN USAGE: "
            f"requests={token_usage.get('requests')}, "
            f"input_tokens={token_usage.get('input_tokens')}, "
            f"output_tokens={token_usage.get('output_tokens')}, "
            f"cost={token_usage.get('cost')}, "
            f"cost_status={token_usage.get('cost_status')}"
        )
    print(
        f"\nExport: python main.py ai export --analysis-id {outcome.analysis_row_id} "
        "--format markdown"
    )


def _handle_ai(args: argparse.Namespace, repository: Repository | None) -> int:
    command = _ai_command_key(getattr(args, "ai_command", None))
    try:
        config = get_ai_config()
    except ValidationError as exc:
        print(f"AI configuration error:\n{exc}", file=sys.stderr)
        return 2

    if command == "config":
        payload = {
            "enabled": config.enabled,
            "provider": config.provider,
            "effective_provider": config.effective_provider,
            "effective_mode": config.effective_mode,
            "is_deterministic": config.is_deterministic,
            "model": config.model,
            "base_url_configured": bool(config.base_url),
            "api_key_configured": config.api_key is not None,
            "timeout_seconds": config.timeout_seconds,
            "max_retries": config.max_retries,
            "max_output_tokens": config.max_output_tokens,
            "run_max_output_tokens": config.run_max_output_tokens,
            "daily_max_output_tokens": config.daily_max_output_tokens,
            "temperature": config.temperature,
            "analysis_language": config.analysis_language,
            "concept_language": config.concept_language,
            "default_export_dir": config.default_export_dir.as_posix(),
            "token_reservation_mode": config.token_reservation_mode,
            "input_overhead_tokens": config.input_overhead_tokens,
            "daily_max_requests": config.daily_max_requests,
            "daily_max_input_tokens": config.daily_max_input_tokens,
            "daily_max_cost": (
                str(config.daily_max_cost) if config.daily_max_cost is not None else None
            ),
            "run_max_requests": config.run_max_requests,
            "run_max_input_tokens": config.run_max_input_tokens,
            "run_max_output_tokens": config.run_max_output_tokens,
            "run_max_cost": (
                str(config.run_max_cost) if config.run_max_cost is not None else None
            ),
            "prices_configured": (
                config.price_input_per_million is not None
                and config.price_output_per_million is not None
            ),
            "cost_currency": config.cost_currency,
            "budget_timezone": config.budget_timezone,
            "originality_similarity_threshold": config.originality_similarity_threshold,
            "originality_min_corpus": config.originality_min_corpus,
            "check_max_output_tokens_order": (
                config.max_output_tokens
                <= config.run_max_output_tokens
                <= config.daily_max_output_tokens
            ),
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print("AI CONFIGURATION (secrets are never displayed)")
            print(
                f"  enabled: {'yes' if payload['enabled'] else 'no'} "
                f"({'deterministic by default' if not payload['enabled'] else payload['effective_mode']})"
            )
            print(f"  provider: {payload['provider']} (effective: {payload['effective_provider']})")
            print(f"  mode: {payload['effective_mode']} / deterministic={payload['is_deterministic']}")
            print(f"  model: {payload['model'] or 'not configured'}")
            print(f"  base_url_configured: {payload['base_url_configured']}")
            print(f"  api_key_configured: {payload['api_key_configured']} (value hidden)")
            print(
                f"  max_output_tokens={payload['max_output_tokens']} <= "
                f"run_max_output_tokens={payload['run_max_output_tokens']} <= "
                f"daily_max_output_tokens={payload['daily_max_output_tokens']} "
                f"(valid={payload['check_max_output_tokens_order']})"
            )
            print(
                f"  daily limits: requests={payload['daily_max_requests']}, "
                f"input_tokens={payload['daily_max_input_tokens']}, "
                f"output_tokens={payload['daily_max_output_tokens']}, "
                f"cost={'none' if payload['daily_max_cost'] is None else payload['daily_max_cost']}"
            )
            print(
                f"  run limits: requests={payload['run_max_requests']}, "
                f"input_tokens={payload['run_max_input_tokens']}, "
                f"output_tokens={payload['run_max_output_tokens']}, "
                f"cost={'none' if payload['run_max_cost'] is None else payload['run_max_cost']}"
            )
            print(
                f"  prices_configured={payload['prices_configured']} "
                f"currency={payload['cost_currency'] or 'n/a'} "
                f"budget_timezone={payload['budget_timezone']}"
            )
            print(
                f"  token_reservation_mode={payload['token_reservation_mode']} "
                f"originality_threshold={payload['originality_similarity_threshold']} "
                f"min_corpus={payload['originality_min_corpus']}"
            )
        return 0

    if command == "provider":
        readiness = provider_readiness(config)
        if args.as_json:
            print(json.dumps(readiness, ensure_ascii=False, indent=2))
        else:
            print("AI PROVIDER READINESS (no network probe performed)")
            print(
                f"  provider: {readiness['provider']} | enabled={readiness['enabled']} | "
                f"mode={readiness['mode']} | ready={readiness['ready']}"
            )
            print(f"  model: {readiness.get('model') or 'not configured'}")
            print(
                f"  base_url_configured={readiness.get('base_url_configured')} "
                f"api_key_configured={readiness.get('api_key_configured')}"
            )
            if readiness.get("issues"):
                print("  issues: " + ", ".join(map(str, readiness["issues"])))
            if readiness["provider"] == "disabled":
                print("  AI is disabled; deterministic Stage 6 analysis remains available.")
            print("  No request was sent. Set environment variables to enable and test explicitly.")
        if not readiness["enabled"]:
            return 0
        return 0 if readiness["ready"] else 1

    if repository is None:
        print(
            f"AI service error: database is required for command {command!r}",
            file=sys.stderr,
        )
        return 1
    try:
        service = AIAnalystService(repository, config=config)
    except Exception as exc:
        print(f"AI service error: {safe_error_message(exc)}", file=sys.stderr)
        return 1

    if command == "backup":
        from discovery.timeutils import utc_now

        timestamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
        if args.output:
            output_path = args.output
        else:
            backup_dir = Path("data") / "backups"
            prefix = "discovery_pre_stage6" if args.kind == "stage6" else "discovery_backup"
            output_path = str(backup_dir / f"{prefix}_{timestamp}.sqlite")
        try:
            if args.kind == "stage6":
                result = create_stage6_backup(
                    repository.db, output_path, overwrite=args.overwrite
                )
            else:
                result = create_database_backup(
                    repository.db, output_path, overwrite=args.overwrite
                )
        except Exception as exc:
            print(f"Backup error: {safe_error_message(exc)}", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0

    if command == "history":
        runs = repository.list_ai_runs(limit=args.limit)
        if args.as_json:
            print(json.dumps(runs, ensure_ascii=False, indent=2, default=str))
            return 0
        if not runs:
            print("No AI analyses saved yet.")
            return 0
        print("AI ANALYSIS HISTORY")
        for run in runs:
            analysis = repository.get_ai_analysis_by_run(int(run["id"]))
            analysis_id = analysis["id"] if analysis is not None else None
            print(
                f"  run=#{run['id']} attempt={run['attempt']} status={run['status']} "
                f"mode={run['mode']} target={run['target_type']}:{run['target_id']} "
                f"type={run['analysis_type']} as_of={_format_timestamp(run['as_of'])} "
                f"analysis=#{analysis_id if analysis_id is not None else 'n/a'} "
                f"run_key={str(run['run_key'])[:12]}..."
            )
        return 0

    if command == "list-concepts":
        concepts = repository.list_ai_concepts(
            limit=args.limit, manual_review_status=args.status
        )
        if args.as_json:
            print(json.dumps(concepts, ensure_ascii=False, indent=2, default=str))
            return 0
        if not concepts:
            print("No AI concepts saved yet.")
            return 0
        print("SAVED AI CONCEPTS")
        for concept in concepts:
            priority = concept.get("priority_components") or {}
            warning = concept.get("similarity_warning") or {}
            print(
                f"  concept=#{concept['id']} key={concept['concept_key']} "
                f"lang={concept['concept_language']} review={concept['manual_review_status']} "
                f"priority={priority.get('priority_category')} "
                f"score={_format_ai_confidence(priority.get('priority_score'))} "
                f"similarity_flagged={warning.get('flagged')}: {concept['name']}"
            )
        return 0

    if command == "budget":
        try:
            if args.run_id is not None:
                usage = service.guard.run_usage(args.run_id)
            else:
                day = args.day
                if day is not None:
                    import re as _re

                    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                        print("Error: --day must use YYYY-MM-DD", file=sys.stderr)
                        return 2
                usage = service.guard.usage(budget_day=day)
        except Exception as exc:
            print(f"Budget error: {safe_error_message(exc)}", file=sys.stderr)
            return 1
        if args.as_json:
            print(usage.model_dump_json(indent=2))
        else:
            print("AI BUDGET USAGE")
            print(
                f"  budget_day={usage.budget_day} timezone={config.budget_timezone} "
                f"ai_enabled={config.enabled} mode={config.effective_mode}"
            )
            print(
                f"  requests: {usage.requests_used} / {config.daily_max_requests}"
            )
            print(
                f"  input_tokens: {usage.input_tokens_used} / {config.daily_max_input_tokens}"
            )
            print(
                f"  output_tokens: {usage.output_tokens_used} / {config.daily_max_output_tokens}"
            )
            print(
                f"  cost: {usage.cost_used if usage.cost_used is not None else 'not configured'} "
                f"{usage.cost_currency or ''} status={usage.cost_status}"
            )
            print(
                f"  entries: active_reserved={usage.active_reserved_entries}, "
                f"expired_consumed={usage.expired_consumed_entries}, "
                f"terminal={usage.terminal_entries}, "
                f"unknown_cost={usage.unknown_cost_entries}"
            )
            print(
                "  defaults: daily requests=50, input=200000, output=100000; "
                "per-run requests=10, input=50000, output=25000; timezone=UTC; no default cost limit"
            )
        return 0

    if command == "usage":
        calls = repository.list_ai_llm_calls(
            ai_run_id=args.run_id,
            budget_day=args.day,
            status=args.status,
            limit=args.limit,
        )
        if args.as_json:
            print(json.dumps(calls, ensure_ascii=False, indent=2, default=str))
            return 0
        if not calls:
            print("No AI LLM calls recorded.")
            return 0
        print("AI LLM CALL LEDGER")
        for call in calls:
            print(
                f"  call=#{call['id']} run={call.get('ai_run_id')} day={call['budget_day']} "
                f"task={call.get('task')} provider={call['provider']} model={call['model']} "
                f"status={call['status']}"
            )
            print(
                f"    reserved: req={call['reserved_requests']} "
                f"in={call['reserved_input_tokens']} out={call['reserved_output_tokens']} "
                f"cost={call.get('reserved_cost')} | actual: req={call.get('actual_requests')} "
                f"in={call.get('actual_input_tokens')} out={call.get('actual_output_tokens')} "
                f"cost={call.get('actual_cost')} | unknown={call['outcome_unknown']} "
                f"pending={call['reconciliation_pending']} late={call['late_response_received']} "
                f"overrun={call['reservation_overrun']}"
            )
        return 0

    if command in {"trend", "opportunity"}:
        if command == "trend":
            positional = getattr(args, "trend_id", None)
            option = getattr(args, "trend_id_option", None)
            target_id = option if option is not None else positional
            label = "trend"
        else:
            positional = getattr(args, "opportunity_id", None)
            option = getattr(args, "opportunity_id_option", None)
            target_id = option if option is not None else positional
            label = "opportunity"
        if target_id is None:
            print(
                f"Error: {label} id is required (positional or --{label}-id)",
                file=sys.stderr,
            )
            return 2
        if positional is not None and option is not None and positional != option:
            print("Error: conflicting target ids", file=sys.stderr)
            return 2
        try:
            outcome = service._analyze(
                label,
                target_id,
                as_of=args.as_of,
                analysis_type=(
                    "trend_explanation" if label == "trend" else "opportunity_portfolio"
                ),
                regenerate=args.regenerate,
                include_concepts=not args.no_concepts,
                max_concepts=args.max_concepts,
            )
        except LookupError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(
                f"Error: {safe_error_message(exc, config.api_key.get_secret_value() if config.api_key else None)}",
                file=sys.stderr,
            )
            return 1
        print_ai_outcome(outcome)
        return 0

    if command == "top":
        try:
            outcomes = service.analyze_top_opportunities(
                limit=args.limit,
                as_of=args.as_of,
                regenerate=args.regenerate,
                include_concepts=not args.no_concepts,
                max_concepts=args.max_concepts,
            )
        except Exception as exc:
            print(
                f"Error: {safe_error_message(exc, config.api_key.get_secret_value() if config.api_key else None)}",
                file=sys.stderr,
            )
            return 1
        if not outcomes:
            print("No opportunities found for the requested as_of.")
            return 0
        for index, outcome in enumerate(outcomes, 1):
            if index > 1:
                print()
            print_ai_outcome(outcome)
        return 0

    if command in {"concepts", "regenerate-concepts"}:
        force_regenerate = bool(args.regenerate) or command == "regenerate-concepts"
        try:
            if args.analysis_id is not None:
                if args.trend_id is not None or args.opportunity_id is not None:
                    print(
                        "Error: provide either --analysis-id or --trend-id/--opportunity-id",
                        file=sys.stderr,
                    )
                    return 2
                existing = service.get_analysis_outcome(args.analysis_id)
                if existing is None:
                    print(f"AI analysis #{args.analysis_id} not found.", file=sys.stderr)
                    return 1
                if existing.concepts and not force_regenerate:
                    print_ai_outcome(existing)
                    return 0
                outcome = service.regenerate_concepts_for_analysis(
                    args.analysis_id, max_concepts=args.max_concepts
                )
            else:
                if (args.trend_id is None) == (args.opportunity_id is None):
                    print(
                        "Error: provide one of --trend-id, --opportunity-id or --analysis-id",
                        file=sys.stderr,
                    )
                    return 2
                target_type = "trend" if args.trend_id is not None else "opportunity"
                target_id = args.trend_id if args.trend_id is not None else args.opportunity_id
                outcome = service.generate_concepts(
                    target_type,
                    target_id,
                    as_of=args.as_of,
                    regenerate=force_regenerate,
                    max_concepts=args.max_concepts,
                )
        except LookupError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(
                f"Error: {safe_error_message(exc, config.api_key.get_secret_value() if config.api_key else None)}",
                file=sys.stderr,
            )
            return 1
        print_ai_outcome(outcome)
        return 0

    if command == "export":
        if (args.run_id is None) == (args.analysis_id is None):
            print(
                "Error: provide exactly one of --run-id or --analysis-id",
                file=sys.stderr,
            )
            return 2
        try:
            content = service.export_analysis(
                analysis_row_id=args.analysis_id,
                run_id=args.run_id,
                fmt=args.export_format,
                output_path=args.output,
            )
        except LookupError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"Error: {safe_error_message(exc)}", file=sys.stderr)
            return 1
        if args.output:
            print(f"Exported AI analysis to {args.output}")
        else:
            print(content)
        return 0

    raise ValueError(f"Unsupported ai command: {command}")


def _handle_queries(args: argparse.Namespace, repository: Repository) -> int:
    action = args.queries_command
    if action == "list":
        rows = repository.list_search_queries(active_only=args.active)
        if not rows:
            print("No search queries configured.")
            return 0
        print("ID   ACTIVE LANG REGION DAYS  ORDER      TYPE             PHRASE")
        for row in rows:
            print(
                f"{row['id']:<4} {'yes' if row['active'] else 'no':<6} "
                f"{row['language'] or '-':<4} {row['region'] or '-':<6} "
                f"{str(row['published_within_days'] if row['published_within_days'] is not None else '-'):<5} "
                f"{row['order']:<10} {row['content_type']:<16} {row['phrase']}"
            )
        return 0

    if action == "add":
        query_id = repository.create_search_query(
            args.query,
            language=_clearable(args.language),
            region=_clearable(args.region),
            published_within_days=args.published_within_days,
            order=args.order or "date",
            category_id=_clearable(args.category_id),
            content_type=args.content_type or "any",
            active=not args.inactive,
        )
        print(f"Created search query #{query_id}.")
        return 0

    if action == "edit":
        changes: dict[str, object] = {}
        for field_name in QUERY_EDITABLE_FIELDS:
            attr_name = "query" if field_name == "phrase" else field_name
            if not hasattr(args, attr_name):
                continue
            value = getattr(args, attr_name)
            if field_name in {"language", "region", "category_id"}:
                value = _clearable(value)
            changes[field_name] = value
        if not changes:
            print("No changes supplied.")
            return 0
        changed = repository.update_search_query(args.query_id, changes)
        print(f"Updated search query #{args.query_id}." if changed else "No changes supplied.")
        return 0

    if action in {"enable", "disable"}:
        found = repository.set_search_query_active(args.query_id, action == "enable")
        if not found:
            print(f"Search query #{args.query_id} not found.", file=sys.stderr)
            return 1
        print(f"Search query #{args.query_id} {'enabled' if action == 'enable' else 'disabled'}.")
        return 0

    if action == "delete":
        if not repository.delete_search_query(args.query_id):
            print(f"Search query #{args.query_id} not found.", file=sys.stderr)
            return 1
        print(f"Deleted search query #{args.query_id}; historical search runs were kept.")
        return 0

    raise ValueError(f"Unsupported queries action: {action}")


def _handle_runs(args: argparse.Namespace, repository: Repository, command: str) -> int:
    if command == "runs":
        runs = repository.list_runs(limit=args.limit)
        if not runs:
            print("No collection runs yet.")
            return 0
        for run in runs:
            print_run_summary(run)
        return 0
    # report: show only the most recent run header.
    runs = repository.list_runs(limit=1)
    if runs:
        print("LAST COLLECTION RUN")
        print_run_summary(runs[0])
        print()
    return 0


def _handle_monitor(
    *,
    settings,
    monitoring_config,
    repository: Repository,
    db,
    client: YouTubeClient,
    telegram_client: TelegramBotClient,
) -> int:
    monitoring_config.require_telegram_token()
    store = MonitorStore(db, clock=repository.now)
    runtime = MonitorRuntime(
        settings=settings,
        monitoring=monitoring_config,
        repository=repository,
        store=store,
        youtube_client=client,
        telegram_client=telegram_client,
        clock=repository.now,
    )
    try:
        print("MONITOR CONFIGURATION")
        print(f"  database: {settings.database_path}")
        print(f"  interval_minutes: {monitoring_config.monitor_interval_minutes}")
        print(
            "  enabled_by_default: "
            f"{'yes' if monitoring_config.monitor_enabled_by_default else 'no'}"
        )
        print("  telegram_token: configured (hidden)")
        print(
            "  telegram_proxy: "
            + (
                "configured (hidden)"
                if monitoring_config.telegram_proxy_configured
                else "direct"
            )
        )
        print(
            "  allowed_chat_ids: "
            + ", ".join(str(item) for item in monitoring_config.telegram_allowed_chat_ids)
        )
        print(
            f"  telegram_poll_timeout_seconds: {monitoring_config.telegram_poll_timeout_seconds}"
        )
        print(
            "  alerts: "
            f"viral={'on' if monitoring_config.alert_viral_enabled else 'off'} "
            f"(min_conf={monitoring_config.alert_viral_min_confidence}, "
            f"min_velocity/h={monitoring_config.alert_viral_min_velocity_per_hour}); "
            f"trend={'on' if monitoring_config.alert_trend_enabled else 'off'} "
            f"(statuses={','.join(monitoring_config.alert_trend_statuses)}, "
            f"min_score={monitoring_config.alert_trend_min_score}, "
            f"min_conf={monitoring_config.alert_trend_min_confidence}); "
            f"opportunity={'on' if monitoring_config.alert_opportunity_enabled else 'off'} "
            f"(categories={','.join(monitoring_config.alert_opportunity_categories)}, "
            f"min_score={monitoring_config.alert_opportunity_min_score}, "
            f"min_conf={monitoring_config.alert_opportunity_min_confidence})"
        )
        print(
            "  repeat: cooldown_minutes="
            f"{monitoring_config.alert_repeat_cooldown_minutes}, "
            f"max_alerts_per_cycle={monitoring_config.monitor_max_alerts_per_cycle}"
        )
        print(
            "  youtube_local_limits: "
            f"search={settings.search_daily_limit}, general={settings.general_daily_limit}"
        )

        telegram_check = runtime.check_telegram_availability()
        if not telegram_check["ok"]:
            print(
                f"Telegram availability: FAILED - {telegram_check['error']}",
                file=sys.stderr,
            )
            return 1
        username = telegram_check.get("username")
        print(
            "Telegram availability: OK"
            + (f" (@{username})" if username else "")
        )

        youtube_check = runtime.check_youtube_availability()
        if youtube_check["ok"]:
            print("YouTube API availability: OK")
        elif youtube_check.get("quota_exhausted"):
            print(
                "YouTube API availability: quota exhausted/blocked "
                f"({youtube_check['error']}); collection will pause until quota reset"
            )
        elif youtube_check.get("error_type") == "AuthenticationError":
            print(
                f"YouTube API availability: FAILED - {youtube_check['error']}",
                file=sys.stderr,
            )
            return 1
        else:
            print(
                "YouTube API availability: WARNING - "
                f"{youtube_check['error']}; monitoring will retry during cycles"
            )

        print(
            "MONITOR READY: send /start in Telegram (or Ctrl+C to stop). "
            "Long polling is active; commands /help /status /stop /last /stats."
        )
        try:
            runtime.run()
        except KeyboardInterrupt:
            print("\nCtrl+C received; stopping monitor...")
            runtime.request_shutdown()
        return 0
    finally:
        runtime.close()


def _handle_stage8(args: argparse.Namespace, repository: Repository | None) -> int:
    action = str(args.stage8_command)
    config = Stage8Config()
    if action == "config":
        print("STAGE 8 CONFIGURATION (local-only defaults; no paid calls)")
        print(f"  thumbnail_storage_dir: {config.thumbnail_storage_dir}")
        print(f"  thumbnail_max_bytes: {config.thumbnail_max_bytes}")
        print(f"  thumbnail_max_pixels: {config.thumbnail_max_pixels}")
        print(f"  worker_enabled: {'yes' if config.worker_enabled else 'no'}")
        print(f"  worker_max_concurrency: {config.worker_max_concurrency}")
        print(f"  worker_poll_interval_seconds: {config.worker_poll_interval_seconds}")
        print(f"  job_lease_seconds: {config.job_lease_seconds}")
        print(f"  job_max_attempts: {config.job_max_attempts}")
        print(
            f"  job_backoff: base={config.job_retry_base_seconds}s "
            f"max={config.job_retry_max_seconds}s"
        )
        print(f"  budget_max_tasks_per_day: {config.budget_max_tasks_per_day}")
        print(
            f"  budget_max_image_fetches_per_day: {config.budget_max_image_fetches_per_day}"
        )
        print(
            f"  budget_max_image_decodes_per_day: {config.budget_max_image_decodes_per_day}"
        )
        print(
            f"  budget_max_vision_calls_per_day: {config.budget_max_vision_calls_per_day}"
        )
        print(
            "  budget_max_paid_cost_micros_per_day: "
            f"{config.budget_max_paid_cost_micros_per_day}"
        )
        print(
            "  vision_adapter_enabled: "
            f"{'yes' if config.vision_adapter_enabled else 'no'}"
        )
        print(f"  pattern_max_videos: {config.pattern_max_videos}")
        print(f"  pattern_max_analysis_seconds: {config.pattern_max_analysis_seconds}")
        print(f"  pattern_bootstrap_iterations: {config.pattern_bootstrap_iterations}")
        print(f"  pattern_random_seed: {config.pattern_random_seed}")
        print(f"  pattern_min_group_videos: {config.pattern_min_group_videos}")
        print(f"  pattern_min_group_channels: {config.pattern_min_group_channels}")
        print(f"  pattern_min_niche_count: {config.pattern_min_niche_count}")
        print(
            "  pattern_success_min_views_per_day: "
            f"{config.pattern_success_min_views_per_day}"
        )
        return 0
    if repository is None:
        raise ValueError("Stage 8 command requires a database")
    db = repository.db
    if action in {"status", "budget"}:
        guard = BudgetGuard(db, config)
        budget_status = guard.status(now=utc_now())
        if action == "status":
            from discovery.patterns.jobs import AnalysisJobStore

            payload = {
                "jobs": AnalysisJobStore(
                    db,
                    lease_seconds=config.job_lease_seconds,
                    max_attempts=config.job_max_attempts,
                    retry_base_seconds=config.job_retry_base_seconds,
                    retry_max_seconds=config.job_retry_max_seconds,
                ).status_counts(),
                "budget": budget_status,
            }
        else:
            payload = {"budget": budget_status}
            if args.events:
                payload["events"] = guard.list_events(limit=args.events)
        if getattr(args, "as_json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0
        if "jobs" in payload:
            print("ANALYSIS JOBS")
            for name, count in payload["jobs"].items():
                print(f"  {name}: {count}")
        budget_data = payload["budget"]
        print(f"BUDGET GUARD ({budget_data['period_key']} UTC)")
        for resource in (
            "tasks",
            "image_fetches",
            "image_decodes",
            "vision_calls",
            "paid_cost_micros",
        ):
            print(
                f"  {resource}: consumed={budget_data['consumed'][resource]}, "
                f"active={budget_data['active_reserved'][resource]}, "
                f"expired={budget_data['expired_reserved'][resource]}, "
                f"available={budget_data['available'][resource]}, "
                f"limit={budget_data['limits'][resource]}"
            )
        if "events" in payload:
            print("RECENT BUDGET EVENTS")
            for event in payload["events"]:
                print(
                    f"  #{event['id']} {event['event_type']} "
                    f"key={event['reservation_key']} resources={event['resources']}"
                )
        return 0
    if action == "enqueue":
        scheduler = Stage8Scheduler(db, config)
        variants = args.variants or ["maxres"]
        result = scheduler.enqueue_for_video(
            args.video_id, variants=variants, priority=args.priority
        )
        print(f"Stage 8 enqueue for {result['video_id']}:")
        for item in result["thumbnail_jobs"]:
            job = item["job"]
            print(
                f"  thumbnail_fetch job #{job['id']} "
                f"{'created' if item['created'] else 'already exists'}"
            )
        for variant in result["missing_variants"]:
            print(f"  no URL metadata for variant {variant}")
        metadata_job = result["metadata_job"]
        if metadata_job is not None:
            job = metadata_job["job"]
            print(
                f"  metadata features job #{job['id']} "
                f"{'created' if metadata_job['created'] else 'already exists'}"
            )
        return 0
    if action == "reconcile-thumbnails":
        store = ThumbnailStore(db, config)
        report = store.reconcile(
            dry_run=not bool(args.apply),
            min_age_seconds=int(args.min_age_seconds),
        )
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
        return 0
    if action == "analyze":
        scheduler = Stage8Scheduler(db, config)
        result = scheduler.enqueue_pattern_analysis(as_of=args.as_of)
        job = result["job"]
        print(
            f"pattern_analysis job #{job['id']} "
            f"{'created' if result['created'] else 'already exists'} "
            f"status={job['status']} as_of={result['as_of']}"
        )
        return 0
    if action == "summary":
        engine = PatternAnalysisEngine(db, config)
        run = engine.get_latest_completed_run()
        if run is None:
            print(
                "No completed pattern analysis found. "
                "Run `python main.py stage8 analyze` and `python main.py stage8 worker`.",
                file=sys.stderr,
            )
            return 1
        run_id = int(run["id"])
        hypotheses = engine.list_hypotheses(run_id=run_id)
        groups: dict[str, list[dict[str, object]]] = {
            "confirmed_associations": [],
            "observed_patterns": [],
            "preliminary_hypotheses": [],
        }
        for hypothesis in hypotheses:
            status = str(hypothesis.get("status") or "")
            if status == "supported":
                bucket = "confirmed_associations"
            elif status == "emerging":
                bucket = "observed_patterns"
            elif status == "preliminary":
                bucket = "preliminary_hypotheses"
            else:
                continue
            evidence = engine.list_evidence(hypothesis_id=int(hypothesis["id"]))
            examples = [
                {
                    "video_id": item.get("video_id"),
                    "channel_id": item.get("channel_id"),
                    "has_feature": item.get("has_feature"),
                }
                for item in evidence
                if item.get("role") == "supporting"
                and item.get("group_name") == "fast_growing"
            ][:3]
            counterexamples = engine.list_counterexamples(
                hypothesis_id=int(hypothesis["id"])
            )
            groups[bucket].append(
                {
                    "hypothesis": hypothesis,
                    "examples": examples,
                    "counterexamples": counterexamples[:3],
                    "counterexamples_count": len(counterexamples),
                }
            )
        if getattr(args, "as_json", False):
            payload = {
                "run": run,
                "groups": groups,
                "counts": {name: len(items) for name, items in groups.items()},
                "interpretation": (
                    "confirmed associations require holdout + channel independence; "
                    "they are statistical associations, not causal success guarantees"
                ),
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0
        print(f"PATTERN SUMMARY - run #{run_id} (as_of={_format_timestamp(run.get('as_of'))})")
        print("  confirmed associations = supported; observed patterns = emerging; preliminary = unconfirmed")
        for name, title in (
            ("confirmed_associations", "CONFIRMED ASSOCIATIONS"),
            ("observed_patterns", "OBSERVED PATTERNS"),
            ("preliminary_hypotheses", "PRELIMINARY HYPOTHESES"),
        ):
            items = groups[name]
            print(f"\n{title} ({len(items)})")
            if not items:
                print("  none")
                continue
            for index, entry in enumerate(items, start=1):
                hypothesis = entry["hypothesis"]
                observed = hypothesis.get("observed_facts") if isinstance(hypothesis.get("observed_facts"), dict) else {}
                print(
                    f"  {index}. {hypothesis.get('name')} "
                    f"[{hypothesis.get('mechanic_type')}, tier={hypothesis.get('evidence_tier') or observed.get('evidence_tier') or 'n/a'}]"
                )
                print(
                    f"     videos={hypothesis.get('supporting_videos')} "
                    f"channels={hypothesis.get('supporting_channels')} "
                    f"niches={hypothesis.get('niche_count')} "
                    f"languages={hypothesis.get('language_count')} "
                    f"cross_niche={bool(hypothesis.get('is_cross_niche'))}"
                )
                association = hypothesis.get("association") if isinstance(hypothesis.get("association"), dict) else {}
                print(
                    f"     direction={association.get('direction')} "
                    f"p={association.get('p_value')} q={association.get('adjusted_p_value')} "
                    f"holdout={association.get('holdout_confirmed')} "
                    f"controls: videos={hypothesis.get('control_videos')} channels={hypothesis.get('control_channels')}"
                )
                examples = entry["examples"]
                if examples:
                    print("     examples: " + ", ".join(str(item.get("video_id")) for item in examples))
                print(f"     counterexamples: {entry['counterexamples_count']}")
        return 0
    if action == "report":
        engine = PatternAnalysisEngine(db, config)
        run = engine.get_latest_completed_run()
        if run is None:
            print(
                "No completed pattern analysis found. "
                "Run `python main.py stage8 analyze` and `python main.py stage8 worker`.",
                file=sys.stderr,
            )
            return 1
        run_id = int(run["id"])
        hypotheses = engine.list_hypotheses(run_id=run_id)
        entries = [
            {
                "hypothesis": hypothesis,
                "counterexamples": engine.list_counterexamples(
                    hypothesis_id=int(hypothesis["id"])
                ),
            }
            for hypothesis in hypotheses
        ]
        confidence_note = (
            "confidence values describe data/evidence quality, not the "
            "probability of success or a causal claim"
        )
        if getattr(args, "as_json", False):
            payload = {
                "run": run,
                "hypotheses_count": len(hypotheses),
                "hypotheses": entries,
                "confidence_note": confidence_note,
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0
        print(f"PATTERN ANALYSIS REPORT — run #{run_id}")
        print(
            f"  as_of={_format_timestamp(run.get('as_of'))} | "
            f"calculated_at={_format_timestamp(run.get('calculated_at'))} | "
            f"algorithm={run.get('algorithm_version')} | status={run.get('status')}"
        )
        print(
            f"  hypotheses={len(hypotheses)} | run_key={run.get('run_key')} | "
            f"input_fingerprint={run.get('input_fingerprint')}"
        )
        print(f"  confidence note: {confidence_note}.")
        run_limitations = run.get("limitations") or []
        print(
            "  limitations: "
            + (
                ", ".join(str(item) for item in run_limitations)
                if run_limitations
                else "none"
            )
        )
        if not hypotheses:
            print("  No hypotheses were produced in this run.")
            return 0
        for index, entry in enumerate(entries, start=1):
            hypothesis = entry["hypothesis"]
            definition = (
                hypothesis.get("definition")
                if isinstance(hypothesis.get("definition"), dict)
                else {}
            )
            observed = (
                hypothesis.get("observed_facts")
                if isinstance(hypothesis.get("observed_facts"), dict)
                else {}
            )
            feature_name = (
                definition.get("feature_name")
                or observed.get("feature_name")
                or "unknown"
            )
            feature_kind = (
                definition.get("feature_kind")
                or observed.get("feature_kind")
                or "unknown"
            )
            direction = (
                definition.get("direction")
                or observed.get("direction")
                or "unknown"
            )
            print(
                f"\n  {index}. {hypothesis.get('name')} "
                f"[{hypothesis.get('hypothesis_key')} v{hypothesis.get('version')}]"
            )
            print(
                f"     status={hypothesis.get('status')} | "
                f"validation={hypothesis.get('validation_status')} | "
                f"feature={feature_name} ({feature_kind}) | direction={direction}"
            )
            print(
                f"     sample: videos={hypothesis.get('sample_videos')} "
                f"channels={hypothesis.get('sample_channels')} | "
                f"control: videos={hypothesis.get('control_videos')} "
                f"channels={hypothesis.get('control_channels')}"
            )
            print(
                f"     supporting: videos={hypothesis.get('supporting_videos')} "
                f"channels={hypothesis.get('supporting_channels')}"
            )
            print(
                "     confidence: "
                f"data={_format_float(hypothesis.get('data_confidence'), 2)} "
                f"evidence={_format_float(hypothesis.get('evidence_confidence'), 2)} "
                "(quality of data/evidence, not probability of success)"
            )
            hypothesis_limitations = hypothesis.get("limitations") or []
            print(
                "     limitations: "
                + (
                    ", ".join(str(item) for item in hypothesis_limitations)
                    if hypothesis_limitations
                    else "none"
                )
            )
            counterexamples = entry["counterexamples"]
            if not counterexamples:
                print("     counterexamples: none")
                continue
            print(f"     counterexamples ({len(counterexamples)}):")
            for counterexample in counterexamples:
                target = (
                    counterexample.get("video_id")
                    or counterexample.get("channel_id")
                    or "-"
                )
                print(
                    f"       - [{counterexample.get('category')}] "
                    f"target={target}: {counterexample.get('reason')}"
                )
        return 0
    if action == "worker":
        if not config.worker_enabled:
            print(
                "Stage 8 worker is disabled by default. "
                "Explicitly enable it with S8_WORKER_ENABLED=true in the environment "
                "or .env, then run `python main.py stage8 worker`.",
                file=sys.stderr,
            )
            return 2
        worker = Stage8Worker(
            db,
            config,
            worker_id=args.worker_id,
            concurrency=args.concurrency,
            poll_interval=args.poll_interval,
            logger=print,
            clock=utc_now,
        )
        if args.once:
            result = worker.run_once()
            print(
                json.dumps(
                    result.as_dict() if result is not None else None,
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return 0
        print(
            f"STAGE 8 WORKER STARTED worker_id={worker.worker_id} "
            f"concurrency={worker.concurrency} max_jobs={args.max_jobs}"
        )
        try:
            stats = worker.run(max_jobs=args.max_jobs)
        except KeyboardInterrupt:
            worker.request_stop()
            print("\nCtrl+C received; stopping worker after current job...")
            return 0
        print(
            "STAGE 8 WORKER STOPPED "
            f"processed={stats['processed']} completed={stats['completed']} "
            f"failed={stats['failed']} pending={stats['pending']} "
            f"lease_lost={stats['lease_lost']} budget_denied={stats['budget_denied']}"
        )
        return 0
    raise ValueError(f"Unsupported stage8 action: {action}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        return 2

    monitoring_config = None
    if args.command == "monitor":
        try:
            monitoring_config = get_monitoring_config()
            monitoring_config.require_telegram_token()
            monitoring_config.require_allowed_chat_ids()
        except (ValidationError, MonitoringConfigurationError) as exc:
            print(f"Monitoring configuration error:\n{exc}", file=sys.stderr)
            return 2

    if args.command in {"stage8", "patterns"}:
        try:
            stage8_precheck = Stage8Config()
        except ValidationError as exc:
            print(f"Stage 8 configuration error:\n{exc}", file=sys.stderr)
            return 2
        if (
            getattr(args, "stage8_command", None) == "worker"
            and not stage8_precheck.worker_enabled
        ):
            print(
                "Stage 8 worker is disabled by default. "
                "Explicitly enable it with S8_WORKER_ENABLED=true in the environment "
                "or .env, then run `python main.py stage8 worker`.",
                file=sys.stderr,
            )
            return 2

    needs_api = args.command in {"discover", "refresh", "channels", "run", "monitor"}
    api_key: str | None = None
    if needs_api:
        try:
            api_key = settings.require_youtube_api_key()
        except ConfigurationError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    client: YouTubeClient | None = None
    ai_command = (
        _ai_command_key(getattr(args, "ai_command", None))
        if args.command in {"ai", "analyst"}
        else None
    )
    # Pure configuration/readiness commands must work without creating or
    # migrating a database. Backup must capture the pre-migration state, so it
    # also must not trigger the automatic upgrade that other CLI commands do.
    if ai_command in {"config", "provider"}:
        return _handle_ai(args, None)
    if (
        args.command in {"stage8", "patterns"}
        and getattr(args, "stage8_command", None) == "config"
    ):
        return _handle_stage8(args, None)
    try:
        if ai_command != "backup":
            # Migrations are idempotent and do not require a YouTube API key.
            upgrade_database(settings.database_url)

        with Database(settings.database_url) as db:
            repository = Repository(
                db,
                snapshot_dedup_interval=timedelta(minutes=settings.snapshot_dedup_minutes),
            )

            if args.command == "migrate":
                version = get_schema_version(db.engine)
                print(f"Database schema is up to date (revision {version}).")
                return 0

            if args.command == "queries":
                return _handle_queries(args, repository)

            if args.command in {"ai", "analyst"}:
                return _handle_ai(args, repository)

            if args.command in {"stage8", "patterns"}:
                return _handle_stage8(args, repository)

            if args.command in {"runs", "report"}:
                _handle_runs(args, repository, args.command)

            if args.command == "analytics":
                analytics_result = _calculate_analytics(
                    repository, args, as_of=args.as_of
                )
                print_analytics_ranking(analytics_result, args)
                return 0

            if args.command == "trends":
                trend_engine = TrendEngine(repository)
                if args.trend_id is not None:
                    detail = trend_engine.get_trend_detail(args.trend_id)
                    if detail is None:
                        print(f"Trend #{args.trend_id} not found.", file=sys.stderr)
                        return 1
                    print_trend_detail(detail)
                    return 0
                trend_result = trend_engine.calculate(
                    as_of=args.as_of, config=TrendConfig()
                )
                print_trends_list(trend_result, args)
                return 0

            if args.command == "opportunities":
                opportunity_engine = OpportunityEngine(repository)
                if args.opportunity_id is not None:
                    detail = opportunity_engine.get_opportunity_detail(args.opportunity_id)
                    if detail is None:
                        print(
                            f"Opportunity #{args.opportunity_id} not found.",
                            file=sys.stderr,
                        )
                        return 1
                    print_opportunity_detail(detail)
                    return 0
                opportunity_result = opportunity_engine.calculate(
                    as_of=args.as_of, config=OpportunityConfig()
                )
                print_opportunities_list(opportunity_result, args)
                return 0

            if args.command == "monitor":
                assert api_key is not None and monitoring_config is not None
                client = YouTubeClient(
                    api_key,
                    timeout=settings.request_timeout_seconds,
                    max_retries=settings.max_retries,
                    base_delay=settings.retry_base_delay_seconds,
                    max_delay=settings.retry_max_delay_seconds,
                )
                telegram_client = TelegramBotClient(
                    monitoring_config.require_telegram_token(),
                    timeout=monitoring_config.telegram_request_timeout_seconds,
                    proxy_url=monitoring_config.get_telegram_proxy_url(),
                )
                return _handle_monitor(
                    settings=settings,
                    monitoring_config=monitoring_config,
                    repository=repository,
                    db=db,
                    client=client,
                    telegram_client=telegram_client,
                )

            if needs_api:
                assert api_key is not None
                client = YouTubeClient(
                    api_key,
                    timeout=settings.request_timeout_seconds,
                    max_retries=settings.max_retries,
                    base_delay=settings.retry_base_delay_seconds,
                    max_delay=settings.retry_max_delay_seconds,
                )
                collector = Collector(client, repository, settings)

                if args.command in {"discover", "run"}:
                    result = collector.discover(
                        max_queries=getattr(args, "max_queries", None),
                        max_pages=getattr(args, "max_pages", None),
                        results_per_query=getattr(args, "results_per_query", None),
                    )
                    print_run_summary(result)
                if args.command in {"refresh", "run"}:
                    result = collector.refresh(
                        video_limit=getattr(args, "video_limit", None),
                        channel_limit=getattr(args, "channel_limit", None),
                    )
                    print_run_summary(result)
                if args.command == "channels":
                    result = collector.refresh_channels(limit=args.limit)
                    print_run_summary(result)

            if args.command in {"report", "run"}:
                # One reference time for both calculated analytics and the legacy
                # leads section, so a historical report cannot mix time points.
                reference_time = args.as_of if args.as_of is not None else utc_now()
                analytics_result = _calculate_analytics(
                    repository, args, as_of=reference_time
                )
                print_analytics_report(analytics_result, args)
                rows = build_report(
                    repository, limit=args.limit, as_of=reference_time
                )
                print_report(rows)
        return 0
    except Exception as exc:
        print(f"Error: {safe_error_message(exc, api_key)}", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
