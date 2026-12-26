from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from discovery.database import (
    AnalyticsRun,
    Database,
    Repository,
    Trend,
    TrendGroupVideo,
    TrendRun,
    TrendScoreHistory,
    VideoMetadataSnapshot,
)
from discovery.database.migrations import upgrade_database
from main import main
from tests.conftest import MutableClock, sqlite_url
from tests.test_trends_engine import AS_OF, add_seeded_video, seed_ai_group

UTC = AS_OF.tzinfo


@pytest.fixture
def cli_db(monkeypatch, tmp_path):
    path = tmp_path / "trends_cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "15")
    return path


def _seed_trend_dataset(path) -> None:
    url = sqlite_url(path)
    upgrade_database(url)
    clock = MutableClock(AS_OF - timedelta(hours=1))
    capture_at = AS_OF - timedelta(hours=1)
    with Database(url) as db:
        repository = Repository(db, clock=clock)
        # Emerging: 3 AI-tools videos across 3 independent channels.
        seed_ai_group(repository, clock, AS_OF, capture_at=capture_at)

        # Growing: 6 current + 3 previous budget-travel videos across 3 channels.
        current_titles = (
            "Budget Travel Hacks",
            "Budget Travel Tips",
            "Budget Travel Destinations",
            "Budget Travel Guide",
            "Budget Travel Packing",
            "Budget Travel Routes",
        )
        for index, title in enumerate(current_titles):
            add_seeded_video(
                repository,
                clock,
                f"tr{index + 1}",
                f"tc{index % 3}",
                title=title,
                tags=("travel", "budget"),
                published_at=AS_OF - timedelta(days=0.5 + index * 0.8),
                capture_at=capture_at,
                latest_views=3000 + index * 50,
                previous_views=3000 + index * 50 - 300,
                language="en",
                category_id="19",
            )
        for index, title in enumerate(("Budget Travel Hacks", "Budget Travel Tips", "Budget Travel Destinations")):
            add_seeded_video(
                repository,
                clock,
                f"tp{index + 1}",
                f"tc{index % 3}",
                title=title,
                tags=("travel", "budget"),
                published_at=AS_OF - timedelta(days=8 + index * 0.5),
                capture_at=capture_at,
                latest_views=2000 + index * 50,
                previous_views=2000 + index * 50 - 300,
                language="en",
                category_id="19",
            )


def _trend_rows(path) -> list[Trend]:
    with Database(sqlite_url(path)) as db:
        with db.session() as session:
            return list(session.scalars(select(Trend).order_by(Trend.id)).all())


def test_trends_cli_works_without_api_key_and_lists_scores_with_explanations(cli_db, capsys):
    _seed_trend_dataset(cli_db)
    as_of_arg = AS_OF.isoformat()

    assert main(["trends", "--as-of", as_of_arg]) == 0
    out = capsys.readouterr().out
    assert "TRENDS — run #1" in out
    assert "algorithm=stage4-trends-v1" in out
    assert "discovered=2" in out
    assert "grouped videos=12/12" in out
    assert "sort=score | status=any | format=all | language=any | showing=2" in out
    assert "emerging" in out and "growing" in out
    assert "ai / ai tools / education" in out
    assert "budget / travel / budget travel" in out
    assert "Trend Score is a separate Stage 4 score, not an Opportunity Score" in out
    assert "YouTube API key is missing" not in out

    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            runs = session.scalars(select(TrendRun)).all()
            assert len(runs) == 1
            run = runs[0]
            assert run.as_of == AS_OF
            assert run.trends_count == 2
            assert run.videos_grouped == 12
            assert run.algorithm_version == "stage4-trends-v1"
            assert run.analytics_run_id is not None
            assert session.query(AnalyticsRun).count() == 1

            trends = session.scalars(select(Trend).order_by(Trend.id)).all()
            assert len(trends) == 2
            by_status = {trend.status: trend for trend in trends}
            assert set(by_status) == {"emerging", "growing"}
            assert by_status["growing"].trend_score > by_status["emerging"].trend_score
            assert session.query(TrendGroupVideo).count() == 12
            assert session.query(TrendScoreHistory).count() == 2
            # Raw metadata snapshots keep the tags used for historical grouping.
            tags = session.scalars(
                select(VideoMetadataSnapshot.tags).where(
                    VideoMetadataSnapshot.video_id == "v1"
                )
            ).one()
            assert tags == ["ai", "education"]

    # Default score ordering: the higher-scoring growing trend comes first.
    assert out.index("budget / travel") < out.index("ai / ai tools")

    # Repeating the same historical calculation is idempotent at the CLI level too.
    assert main(["trends", "--as-of", as_of_arg]) == 0
    repeated = capsys.readouterr().out
    assert "(reused existing calculation)" in repeated
    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            assert session.query(TrendRun).count() == 1
            assert session.query(AnalyticsRun).count() == 1
            assert session.query(Trend).count() == 2


def test_trends_cli_filters_status_language_format_and_sorts(cli_db, capsys):
    _seed_trend_dataset(cli_db)
    as_of_arg = AS_OF.isoformat()

    # Status filter.
    assert main(["trends", "--as-of", as_of_arg, "--status", "growing"]) == 0
    out = capsys.readouterr().out
    assert "showing=1" in out
    assert "budget / travel" in out
    assert "ai / ai tools" not in out
    assert "emerging" not in out.split("sort=")[1]

    assert main(["trends", "--as-of", as_of_arg, "--status", "emerging"]) == 0
    out = capsys.readouterr().out
    assert "showing=1" in out
    assert "ai / ai tools" in out
    assert "budget / travel" not in out

    # Language filter matches the language distribution (AI group contains de).
    assert main(["trends", "--as-of", as_of_arg, "--language", "de"]) == 0
    out = capsys.readouterr().out
    assert "showing=1" in out
    assert "ai / ai tools" in out
    assert "budget / travel" not in out

    # Format filters use current-window format distribution.
    assert main(["trends", "--as-of", as_of_arg, "--format", "short_candidate"]) == 0
    out = capsys.readouterr().out
    assert "showing=1" in out
    assert "ai / ai tools" in out
    assert "budget / travel" not in out

    assert main(["trends", "--as-of", as_of_arg, "--format", "long_form"]) == 0
    out = capsys.readouterr().out
    assert "showing=2" in out

    assert main(["trends", "--as-of", as_of_arg, "--format", "unknown"]) == 0
    out = capsys.readouterr().out
    assert "showing=0" in out
    assert "No trends match the filters." in out

    # Sorting by content growth: the growing travel group has ~100, AI emerging ~37.5.
    assert main(
        ["trends", "--as-of", as_of_arg, "--sort", "content_growth", "--limit", "1"]
    ) == 0
    out = capsys.readouterr().out
    assert "sort=content_growth" in out
    assert "showing=1" in out
    assert "budget / travel" in out
    assert "ai / ai tools" not in out

    # Invalid filter combinations yield a clean empty list.
    assert main(
        ["trends", "--as-of", as_of_arg, "--status", "declining", "--language", "de"]
    ) == 0
    out = capsys.readouterr().out
    assert "showing=0" in out
    assert "No trends match the filters." in out


def test_trends_cli_detail_shows_videos_channels_components_windows_and_history(cli_db, capsys):
    _seed_trend_dataset(cli_db)
    as_of_arg = AS_OF.isoformat()
    assert main(["trends", "--as-of", as_of_arg]) == 0
    capsys.readouterr()
    trends = _trend_rows(cli_db)
    assert len(trends) == 2
    ai_trend = [trend for trend in trends if "ai tools" in trend.label][0]
    travel_trend = [trend for trend in trends if "budget travel" in trend.label][0]

    assert main(["trends", "--trend-id", str(ai_trend.id)]) == 0
    detail = capsys.readouterr().out
    assert f"TREND #{ai_trend.id} — {ai_trend.label}" in detail
    assert f"status={ai_trend.status} | trend_score={ai_trend.trend_score:.2f}/100" in detail
    assert "Trend Score summary:" in detail
    assert "method:" in detail
    assert "Components (score 0-100 | declared weight | used weight | basis):" in detail
    for component in (
        "content_growth",
        "view_growth",
        "channel_spread",
        "outlier_density",
        "recency",
        "data_confidence",
    ):
        assert component in detail
    assert "Missing components (omitted, weights renormalized):" in detail
    assert "Windows (current vs previous equal window):" in detail
    for window_label in ("24h", "7d:", "30d:"):
        assert window_label in detail
    assert "Videos (3):" in detail
    for title in ("AI Tools for Teachers", "AI Tools for Students", "AI Tools for Schools"):
        assert title in detail
    assert "matched keywords=" in detail and "tags=" in detail and "signals=" in detail
    assert "Channels (3):" in detail
    for channel_id in ("c1", "c2", "c3"):
        assert channel_id in detail
    assert "Trend Score history for the same signature (1):" in detail
    assert f"trend=#{ai_trend.id}" in detail

    # Detail for another trend does not recalculate or add rows.
    assert main(["trends", "--trend-id", str(travel_trend.id)]) == 0
    travel_detail = capsys.readouterr().out
    assert "Videos (9):" in travel_detail
    assert "Budget Travel Hacks" in travel_detail
    assert "Channels (3):" in travel_detail
    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            assert session.query(TrendRun).count() == 1
            assert session.query(AnalyticsRun).count() == 1
            assert session.query(Trend).count() == 2

    assert main(["trends", "--trend-id", "999999"]) == 1
    err = capsys.readouterr().err
    assert "Trend #999999 not found." in err


def test_trends_cli_empty_database_and_missing_trend_id(cli_db, capsys):
    assert main(["trends", "--as-of", AS_OF.isoformat()]) == 0
    out = capsys.readouterr().out
    assert "discovered=0" in out
    assert "No thematic trends discovered at this cutoff." in out
    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            assert session.query(TrendRun).count() == 1
            run = session.scalars(select(TrendRun)).one()
            assert run.trends_count == 0
            assert session.query(Trend).count() == 0
            assert session.query(TrendGroupVideo).count() == 0
            assert session.query(TrendScoreHistory).count() == 0

    assert main(["trends", "--trend-id", "1"]) == 1
    assert "Trend #1 not found." in capsys.readouterr().err


def test_trends_cli_does_not_require_api_key_even_without_env_value(cli_db, monkeypatch, capsys):
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    _seed_trend_dataset(cli_db)
    assert main(["trends", "--as-of", AS_OF.isoformat()]) == 0
    out = capsys.readouterr().out
    assert "TRENDS — run #1" in out
    assert "YouTube API key is missing" not in out


def test_trends_cli_rejects_invalid_options(cli_db):
    for argv in (
        ["trends", "--status", "viral"],
        ["trends", "--format", "shorts"],
        ["trends", "--sort", "views"],
        ["trends", "--limit", "0"],
        ["trends", "--as-of", "not-a-date"],
        ["trends", "--trend-id", "0"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            main(argv)
        assert exc_info.value.code == 2
