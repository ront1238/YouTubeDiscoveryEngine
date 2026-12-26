from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta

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
from discovery.database import Database, Repository
from discovery.database.migrations import get_schema_version, upgrade_database
from discovery.database.records import (
    CONTENT_TYPES,
    normalize_search_query,
)
from discovery.timeutils import parse_utc, utc_now
from discovery.analytics.selection import FORMAT_FILTERS, SORT_FIELDS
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

    runs = sub.add_parser("runs", help="Show recent collection runs and API usage")
    runs.add_argument("--limit", type=positive_int, default=10)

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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        settings = get_settings()
    except ValidationError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        return 2

    needs_api = args.command in {"discover", "refresh", "channels", "run"}
    api_key: str | None = None
    if needs_api:
        try:
            api_key = settings.require_youtube_api_key()
        except ConfigurationError as exc:
            print(str(exc), file=sys.stderr)
            return 2

    client: YouTubeClient | None = None
    try:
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
