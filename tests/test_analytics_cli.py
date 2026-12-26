from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from discovery.analytics import filter_rows, select_ranked, select_section, sort_rows
from discovery.database import (
    AnalyticsRun,
    Channel,
    ChannelBaseline,
    Database,
    Video,
    VideoMetadataSnapshot,
    VideoMetric,
    VideoSnapshot,
)
from discovery.database.migrations import upgrade_database
from discovery.timeutils import utc_now
from main import main
from tests.conftest import sqlite_url

UTC = timezone.utc


@pytest.fixture
def cli_db(monkeypatch, tmp_path):
    path = tmp_path / "analytics_cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "15")
    return path


def _add_channel(session, channel_id: str, now: datetime) -> None:
    session.add(
        Channel(
            channel_id=channel_id,
            title=f"Channel {channel_id}",
            tracked=True,
            created_at=now,
            updated_at=now,
        )
    )


def _add_video(
    session,
    video_id: str,
    channel_id: str,
    now: datetime,
    *,
    published_days_ago: float,
    video_format: str,
    snapshots: list[tuple[float, int]],
    title: str | None = None,
    language: str | None = "en",
    audio_language: str | None = None,
) -> None:
    session.add(
        Video(
            video_id=video_id,
            channel_id=channel_id,
            channel_title=f"Channel {channel_id}",
            title=title or f"Video {video_id}",
            description="",
            published_at=now - timedelta(days=published_days_ago),
            duration="PT10M",
            duration_seconds=600,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            default_language=language,
            default_audio_language=audio_language,
            format=video_format,
            format_is_estimate=True,
            created_at=now,
            updated_at=now,
        )
    )
    session.flush()
    session.add(
        VideoMetadataSnapshot(
            video_id=video_id,
            run_id=None,
            captured_at=now - timedelta(hours=4),
            format=video_format,
            format_is_estimate=True,
            default_language=language,
            default_audio_language=audio_language,
            category_id=None,
            duration_seconds=600,
            title=title or f"Video {video_id}",
            channel_id=channel_id,
        )
    )
    for hours_ago, views in snapshots:
        session.add(
            VideoSnapshot(
                video_id=video_id,
                captured_at=now - timedelta(hours=hours_ago),
                view_count=views,
            )
        )


def _seed_analytics_dataset(path, now: datetime | None = None) -> datetime:
    now = now or utc_now()
    upgrade_database(sqlite_url(path))
    with Database(sqlite_url(path)) as db:
        with db.session() as session:
            _add_channel(session, "c1", now)
            _add_channel(session, "c2", now)

            # Five normal long-form peers on c1.
            peer_latest = [120, 122, 118, 125, 121]
            for index, latest in enumerate(peer_latest, start=1):
                _add_video(
                    session,
                    f"peer{index}",
                    "c1",
                    now,
                    published_days_ago=10,
                    video_format="long_form",
                    snapshots=[(1, latest - 20), (0, latest)],
                    title=f"Peer {index}",
                )

            # c1 outlier: 100 -> 300 -> 2000, accelerating and rapid.
            _add_video(
                session,
                "outlier_long",
                "c1",
                now,
                published_days_ago=10,
                video_format="long_form",
                snapshots=[(2, 100), (1, 300), (0, 2000)],
                title="Outlier Long",
            )
            # Shorts candidates: one rapid, one slow; no 5 short peers -> no outlier.
            _add_video(
                session,
                "short_rapid",
                "c1",
                now,
                published_days_ago=2,
                video_format="short_candidate",
                snapshots=[(1, 500), (0, 1100)],
                title="Short Rapid",
            )
            _add_video(
                session,
                "short_slow",
                "c1",
                now,
                published_days_ago=2,
                video_format="short_candidate",
                snapshots=[(1, 100), (0, 110)],
                title="Short Slow",
            )

            # c2 accelerating Russian long-form video.
            _add_video(
                session,
                "ru_long",
                "c2",
                now,
                published_days_ago=3,
                video_format="long_form",
                snapshots=[(3, 0), (2, 100), (0, 500)],
                title="Russian Long",
                language="ru",
            )
            # c2 stale unknown-format video (latest observation 48h old).
            _add_video(
                session,
                "old_stale",
                "c2",
                now,
                published_days_ago=10,
                video_format="unknown",
                snapshots=[(50, 100), (48, 500)],
                title="Old Stale",
                language=None,
            )
            # c2 decrease then recovery, English audio metadata only.
            _add_video(
                session,
                "bad_decrease",
                "c2",
                now,
                published_days_ago=1,
                video_format="long_form",
                snapshots=[(2, 1000), (1, 900), (0, 1500)],
                title="Bad Decrease",
                language=None,
                audio_language="en-US",
            )
    return now


def _row(video_id: str, **overrides) -> dict[str, object]:
    row: dict[str, object] = {
        "video_id": video_id,
        "title": video_id,
        "format": "long_form",
        "default_language": "en",
        "default_audio_language": None,
        "velocity_per_hour": 10.0,
        "acceleration_per_hour2": None,
        "outlier_score": None,
        "data_confidence": 0.8,
        "rapid_growth": False,
        "accelerating": None,
        "outlier": None,
        "insufficient_data": False,
    }
    row.update(overrides)
    return row


def test_selection_filters_sorting_and_null_ordering():
    rows = [
        _row("a", format="short_candidate", velocity_per_hour=200.0, acceleration_per_hour2=100.0, outlier_score=5.0, data_confidence=0.9),
        _row("b", format="long_form", default_language="ru", velocity_per_hour=50.0, acceleration_per_hour2=-50.0, outlier_score=1.0, data_confidence=0.6),
        _row("c", format="unknown", default_language=None, velocity_per_hour=None, acceleration_per_hour2=None, outlier_score=None, data_confidence=0.2),
        _row("d", format="long_form", default_language=None, default_audio_language="en-US", velocity_per_hour=300.0, acceleration_per_hour2=None, outlier_score=2.0, data_confidence=0.7),
    ]

    assert [r["video_id"] for r in sort_rows(rows, sort_by="velocity")] == ["d", "a", "b", "c"]
    # NULL metrics go last; equal keys are ordered by video_id ascending.
    assert [r["video_id"] for r in sort_rows(rows, sort_by="acceleration")] == ["a", "b", "c", "d"]
    assert [r["video_id"] for r in sort_rows(rows, sort_by="outlier")] == ["a", "d", "b", "c"]
    # Tie break is video_id ascending.
    tied = [_row("z", velocity_per_hour=10.0), _row("m", velocity_per_hour=10.0)]
    assert [r["video_id"] for r in sort_rows(tied, sort_by="velocity")] == ["m", "z"]

    assert [r["video_id"] for r in filter_rows(rows, format_filter="short_candidate")] == ["a"]
    assert [r["video_id"] for r in filter_rows(rows, language="en")] == ["a", "d"]
    assert [r["video_id"] for r in filter_rows(rows, language="en-US")] == ["d"]
    assert [r["video_id"] for r in filter_rows(rows, language=None)] == ["a", "b", "c", "d"]

    assert [r["video_id"] for r in select_ranked(rows, sort_by="velocity", limit=2)] == ["d", "a"]
    assert [r["video_id"] for r in select_ranked(rows, sort_by="outlier", min_confidence=0.7, limit=10)] == ["a", "d"]
    assert [r["video_id"] for r in select_ranked(rows, format_filter="long_form", language="en", sort_by="velocity", limit=10)] == ["d"]
    assert [r["video_id"] for r in select_ranked(rows, format_filter="long_form", language="ru", sort_by="velocity", limit=10)] == ["b"]

    insufficient_flag_rows = [
        _row("x", insufficient_data=True, data_confidence=0.2),
        _row("y", insufficient_data=True, data_confidence=0.4),
        _row("z", insufficient_data=False, data_confidence=0.9),
    ]
    section = select_section(
        insufficient_flag_rows,
        flag="insufficient_data",
        sort_by="confidence",
        ascending=True,
        limit=10,
    )
    assert [r["video_id"] for r in section] == ["x", "y"]

    with pytest.raises(ValueError):
        filter_rows(rows, format_filter="shorts")
    with pytest.raises(ValueError):
        sort_rows(rows, sort_by="views")
    with pytest.raises(ValueError):
        select_ranked(rows, limit=0)
    with pytest.raises(ValueError):
        filter_rows(rows, min_confidence=1.5)


def test_analytics_cli_velocity_sort_and_persisted_run(cli_db, capsys):
    _seed_analytics_dataset(cli_db)

    assert main(["analytics", "--sort", "velocity", "--limit", "3"]) == 0
    out = capsys.readouterr().out
    assert "ANALYTICS RANKING — run #1" in out
    assert "algorithm=stage3-analytics-v1" in out
    assert "sort=velocity | format=all | language=any | showing=3" in out
    assert "analyzed=11 | insufficient=1 | channel baselines=1" in out
    # Outlier Long has the highest velocity (1700/h); the next two are the 600/h videos.
    assert out.index("Outlier Long") < out.index("Short Rapid")
    assert "Bad Decrease" in out
    assert "Russian Long" not in out  # 400/h is below the top-3 cutoff
    for required in (
        "delta period:",
        "snapshots:",
        "last:",
        "velocity:",
        "acceleration:",
        "outlier:",
        "confidence:",
        "signals:",
    ):
        assert required in out

    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            runs = session.scalars(select(AnalyticsRun)).all()
            assert len(runs) == 1
            assert runs[0].status == "completed"
            assert runs[0].algorithm_version == "stage3-analytics-v1"
            assert runs[0].videos_analyzed == 11
            assert runs[0].videos_insufficient == 1
            assert runs[0].period_days == 30
            assert runs[0].min_confidence == 0.5
            assert session.query(VideoMetric).count() == 11
            baselines = session.scalars(select(ChannelBaseline)).all()
            assert len(baselines) == 1
            assert baselines[0].channel_id == "c1"
            assert baselines[0].format == "long_form"
            assert baselines[0].sample_size == 6
            outlier_metric = session.scalars(
                select(VideoMetric).where(VideoMetric.video_id == "outlier_long")
            ).one()
            assert outlier_metric.rapid_growth is True
            assert outlier_metric.accelerating is True
            assert outlier_metric.outlier is True
            assert set(outlier_metric.viral_labels) == {
                "rapid_growth",
                "accelerating",
                "outlier",
            }
            assert outlier_metric.source_snapshot_ids
            assert len(outlier_metric.source_snapshot_ids) == 3
            assert outlier_metric.peer_snapshot_ids and len(outlier_metric.peer_snapshot_ids) == 5


def test_analytics_cli_format_language_confidence_filters_and_outlier_sort(cli_db, capsys):
    _seed_analytics_dataset(cli_db)

    assert main(
        [
            "analytics",
            "--format",
            "short_candidate",
            "--language",
            "en",
            "--min-confidence",
            "0.5",
            "--sort",
            "outlier",
            "--limit",
            "10",
        ]
    ) == 0
    out = capsys.readouterr().out
    assert "sort=outlier | format=short_candidate | language=en | showing=2" in out
    assert "Short Rapid" in out
    assert "Short Slow" in out
    assert "Outlier Long" not in out
    assert "Russian Long" not in out

    # Russian language + long_form picks ru_long only (short/any other excluded).
    assert main(
        ["analytics", "--language", "ru", "--format", "long_form", "--sort", "acceleration", "--limit", "10"]
    ) == 0
    out_ru = capsys.readouterr().out
    assert "showing=1" in out_ru
    assert "Russian Long" in out_ru
    assert "Outlier Long" not in out_ru

    # Min confidence above 0.6 removes normal 0.658 rows? No: they stay. 0.7 removes them.
    assert main(["analytics", "--min-confidence", "0.7", "--sort", "velocity", "--limit", "20"]) == 0
    out_conf = capsys.readouterr().out
    assert "Outlier Long" in out_conf
    assert "Russian Long" in out_conf  # confidence 0.735
    assert "Old Stale" not in out_conf
    assert "Short Rapid" not in out_conf  # confidence 0.658 < 0.7
    assert "Peer 1" not in out_conf

    # Filtering by language en also matches c2's en-US defaultAudioLanguage.
    assert main(["analytics", "--language", "en", "--sort", "outlier", "--limit", "20"]) == 0
    out_en = capsys.readouterr().out
    assert "Bad Decrease" in out_en
    assert "Russian Long" not in out_en

    # Outlier sorting: Outlier Long is the only confirmed outlier; NULL scores go last.
    assert main(["analytics", "--sort", "outlier", "--limit", "10", "--min-confidence", "0.5"]) == 0
    out_outlier = capsys.readouterr().out
    assert out_outlier.index("Outlier Long") < out_outlier.index("Short Rapid")
    assert out_outlier.index("Outlier Long") < out_outlier.index("Bad Decrease")


def test_analytics_cli_acceleration_sort_puts_unknown_values_last(cli_db, capsys):
    _seed_analytics_dataset(cli_db)
    assert main(["analytics", "--sort", "acceleration", "--limit", "4"]) == 0
    out = capsys.readouterr().out
    assert "sort=acceleration" in out
    assert out.index("Outlier Long") < out.index("Russian Long")
    assert "acceleration: n/a/h² (unknown)" in out
    # Outlier Long acceleration = 1500/h², Russian Long = (200-100)/1.5 = 66.67/h².
    assert "1,500.00/h² (accelerating)" in out
    assert "66.67/h² (accelerating)" in out


def test_report_includes_analytics_sections_fields_and_legacy_leads(cli_db, capsys):
    _seed_analytics_dataset(cli_db)
    assert main(["report", "--limit", "5"]) == 0
    out = capsys.readouterr().out

    for header in (
        "GROWTH ANALYTICS — run #1",
        "FASTEST GROWING VIDEOS (rapid growth)",
        "VIDEOS WITH GROWING ACCELERATION",
        "OUTLIER PUBLICATIONS VS CHANNEL",
        "INSUFFICIENT HISTORY / LOW CONFIDENCE",
        "TOP PRELIMINARY LEADS",
    ):
        assert header in out
    assert "as_of=" in out
    assert "period=30d | min_confidence=0.50 | analyzed=11 | insufficient=1" in out

    rapid_section = out.split("FASTEST GROWING VIDEOS (rapid growth)")[1].split(
        "VIDEOS WITH GROWING ACCELERATION"
    )[0]
    assert "Outlier Long" in rapid_section
    assert "Short Rapid" in rapid_section
    assert "Short Slow" not in rapid_section
    assert "Old Stale" not in rapid_section

    accel_section = out.split("VIDEOS WITH GROWING ACCELERATION")[1].split(
        "OUTLIER PUBLICATIONS VS CHANNEL"
    )[0]
    assert "Outlier Long" in accel_section
    assert "Russian Long" in accel_section
    assert "Short Rapid" not in accel_section

    outlier_section = out.split("OUTLIER PUBLICATIONS VS CHANNEL")[1].split(
        "INSUFFICIENT HISTORY / LOW CONFIDENCE"
    )[0]
    assert "Outlier Long" in outlier_section
    assert "Insufficient" not in outlier_section

    insufficient_section = out.split("INSUFFICIENT HISTORY / LOW CONFIDENCE")[1].split(
        "TOP PRELIMINARY LEADS"
    )[0]
    assert "Old Stale" in insufficient_section
    assert "data reasons: stale_data" in insufficient_section
    assert "Outlier Long" not in insufficient_section

    # Required row fields are printed and missing values are shown as n/a, not invented.
    assert "age: 10.00 d" in out
    assert "views: 2,000" in out
    assert "delta period: +1,900" in out
    assert "velocity: 1,700.00/h" in out
    assert "acceleration: 1,500.00/h² (accelerating)" in out
    assert "outlier: " in out and "(outlier)" in out
    assert "confidence: 0.73" in out
    assert "snapshots: 2" in out
    assert "last: n/a" in out or "last: 20" in out
    assert "(unknown)" in out
    assert "n/a" in out


def test_analytics_and_report_work_on_empty_database_without_api_key(cli_db, capsys):
    assert main(["analytics"]) == 0
    out = capsys.readouterr().out
    assert "ANALYTICS RANKING — run #1" in out
    assert "analyzed=0 | insufficient=0 | channel baselines=0" in out
    assert "No videos available for analytics." in out

    assert main(["report"]) == 0
    report_out = capsys.readouterr().out
    assert "GROWTH ANALYTICS — run #2" in report_out
    assert report_out.count("No videos available for analytics.") == 1
    assert "No videos in the database yet" in report_out

    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            runs = session.scalars(select(AnalyticsRun).order_by(AnalyticsRun.id)).all()
            assert len(runs) == 2
            assert [run.videos_analyzed for run in runs] == [0, 0]
            assert session.query(VideoMetric).count() == 0
            assert session.query(ChannelBaseline).count() == 0


def test_analytics_cli_supports_period_and_as_of_arguments(cli_db, capsys):
    now = _seed_analytics_dataset(cli_db)
    as_of = now - timedelta(hours=1)
    # At as_of=now-1h: outlier_long has only 2 snapshots (100, 300), latest_views=300.
    assert main(
        [
            "analytics",
            "--as-of",
            as_of.isoformat(),
            "--period-days",
            "7",
            "--sort",
            "velocity",
            "--limit",
            "20",
        ]
    ) == 0
    out = capsys.readouterr().out
    assert "period=7d" in out
    assert "analyzed=11" in out
    assert "views: 300" in out  # outlier_long views as of the historical cutoff
    assert "views: 2,000" not in out  # future snapshot not leaked

    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            run = session.scalars(select(AnalyticsRun)).one()
            assert run.period_days == 7
            assert run.as_of == as_of
            metric = session.scalars(
                select(VideoMetric).where(VideoMetric.video_id == "outlier_long")
            ).one()
            assert metric.latest_views == 300
            assert len(metric.source_snapshot_ids) == 2


def test_analytics_cli_rejects_invalid_options(cli_db):
    for argv in (
        ["analytics", "--min-confidence", "1.1"],
        ["analytics", "--min-confidence", "-0.1"],
        ["analytics", "--format", "shorts"],
        ["analytics", "--sort", "views"],
        ["analytics", "--period-days", "0"],
        ["analytics", "--limit", "0"],
        ["analytics", "--as-of", "not-a-date"],
        ["report", "--format", "shorts"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            main(argv)
        assert exc_info.value.code == 2


def test_analytics_is_offline_even_when_api_key_missing(cli_db, monkeypatch, capsys):
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    assert main(["analytics"]) == 0
    out = capsys.readouterr().out
    assert "ANALYTICS RANKING" in out
    assert "YouTube API key is missing" not in out
