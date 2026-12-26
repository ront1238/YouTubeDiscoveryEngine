from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

import main as main_module
from discovery.database import (
    ChannelData,
    ChannelSnapshot,
    ChannelStats,
    CollectionRun,
    Database,
    Repository,
    RunProgress,
)
from discovery.database.migrations import upgrade_database
from main import build_parser, main
from tests.conftest import MutableClock, sqlite_url
from tests.fakes import FakeClient

UTC = timezone.utc


@pytest.fixture
def cli_db(monkeypatch, tmp_path):
    path = tmp_path / "cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "15")
    monkeypatch.setenv("MAX_SEARCH_QUERIES", "12")
    monkeypatch.setenv("MAX_PAGES_PER_QUERY", "2")
    monkeypatch.setenv("MAX_RESULTS_PER_QUERY", "25")
    monkeypatch.setenv("LOOKBACK_DAYS", "14")
    monkeypatch.setenv("RETRY_BASE_DELAY_SECONDS", "0.01")
    monkeypatch.setenv("RETRY_MAX_DELAY_SECONDS", "0.1")
    return path


def _clock() -> MutableClock:
    return MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))


def test_queries_cli_add_list_edit_enable_disable_delete_without_api_key(cli_db, capsys):
    assert main(["migrate"]) == 0
    capsys.readouterr()

    assert main(
        [
            "queries",
            "add",
            "--query",
            "  AI   tools ",
            "--language",
            "EN",
            "--region",
            "us",
            "--published-within-days",
            "7",
            "--order",
            "view_count",
            "--category-id",
            "28",
            "--content-type",
            "short_candidate",
        ]
    ) == 0
    assert "Created search query #13." in capsys.readouterr().out

    with Database(sqlite_url(cli_db)) as db:
        repo = Repository(db, clock=_clock())
        created = repo.get_search_query(13)
        assert created is not None
        assert created["phrase"] == "AI tools"
        assert created["language"] == "en"
        assert created["region"] == "US"
        assert created["order"] == "viewCount"
        assert created["published_within_days"] == 7
        assert created["category_id"] == "28"
        assert created["content_type"] == "short_candidate"
        assert created["active"] is True

    assert main(["queries", "list"]) == 0
    listing = capsys.readouterr().out
    assert "AI tools" in listing
    assert "short_candidate" in listing
    assert "viewCount" in listing
    assert "viral challenge" in listing

    assert main(
        [
            "queries",
            "edit",
            "13",
            "--query",
            "New phrase",
            "--language",
            "none",
            "--region",
            "none",
            "--published-within-days",
            "none",
            "--category-id",
            "none",
            "--order",
            "relevance",
            "--content-type",
            "long_form",
        ]
    ) == 0
    assert "Updated search query #13." in capsys.readouterr().out
    with Database(sqlite_url(cli_db)) as db:
        repo = Repository(db, clock=_clock())
        edited = repo.get_search_query(13)
        assert edited["phrase"] == "New phrase"
        assert edited["language"] is None
        assert edited["region"] is None
        assert edited["published_within_days"] is None
        assert edited["category_id"] is None
        assert edited["order"] == "relevance"
        assert edited["content_type"] == "long_form"

    assert main(["queries", "edit", "13"]) == 0
    assert "No changes supplied." in capsys.readouterr().out

    assert main(["queries", "disable", "13"]) == 0
    assert "disabled" in capsys.readouterr().out
    assert main(["queries", "list", "--active"]) == 0
    assert "New phrase" not in capsys.readouterr().out
    assert main(["queries", "enable", "13"]) == 0
    assert "enabled" in capsys.readouterr().out
    assert main(["queries", "list", "--active"]) == 0
    assert "New phrase" in capsys.readouterr().out

    assert main(["queries", "delete", "13"]) == 0
    out = capsys.readouterr().out
    assert "Deleted search query #13" in out
    assert "historical search runs were kept" in out
    with Database(sqlite_url(cli_db)) as db:
        assert Repository(db, clock=_clock()).get_search_query(13) is None


def test_queries_cli_reports_not_found_and_validation_errors(cli_db, capsys):
    assert main(["migrate"]) == 0
    capsys.readouterr()

    assert main(["queries", "disable", "999"]) == 1
    assert "not found" in capsys.readouterr().err
    assert main(["queries", "delete", "999"]) == 1
    assert "not found" in capsys.readouterr().err
    assert main(["queries", "edit", "999", "--query", "x"]) == 1
    assert "LookupError" in capsys.readouterr().err

    assert main(["queries", "add", "--query", "bad region", "--region", "USA"]) == 1
    err = capsys.readouterr().err
    assert "ValueError" in err and "region" in err
    with Database(sqlite_url(cli_db)) as db:
        assert Repository(db, clock=_clock()).list_search_queries()[-1]["phrase"] == "business case study"
        with db.session() as session:
            assert session.scalars(select(CollectionRun)).all() == []


def test_queries_cli_parser_rejects_invalid_choices(cli_db):
    with pytest.raises(SystemExit) as exc_info:
        main(["queries", "add", "--query", "q", "--order", "newest"])
    assert exc_info.value.code == 2
    with pytest.raises(SystemExit) as exc_info:
        main(["queries", "add", "--query", "q", "--content-type", "shorts"])
    assert exc_info.value.code == 2


def test_report_and_runs_show_last_run_usage_and_errors_offline(cli_db, capsys):
    upgrade_database(sqlite_url(cli_db))
    with Database(sqlite_url(cli_db)) as db:
        repo = Repository(db, clock=_clock())
        run_id = repo.start_run("discover")
        repo.increment_run_api_call(run_id, "search.list")
        repo.increment_run_api_call(run_id, "search.list")
        repo.increment_run_api_call(run_id, "videos.list")
        repo.increment_run_api_call(run_id, "channels.list")
        repo.add_search_run(
            "partial query",
            25,
            run_id=run_id,
            search_query_id=1,
            pages_fetched=2,
            status="partial",
            error="RateLimitError: page 2 failed",
        )
        repo.finish_run(
            run_id,
            status="partial",
            error="RateLimitError: page 2 failed key=***",
            progress=RunProgress(
                search_queries_processed=2,
                search_pages_fetched=3,
                videos_found=10,
                videos_new=4,
                videos_updated=5,
                channels_processed=2,
                items_skipped=1,
            ),
        )

    assert main(["report"]) == 0
    report_out = capsys.readouterr().out
    assert "LAST COLLECTION RUN" in report_out
    assert "Run #1 [discover] status=partial, errors=1" in report_out
    assert "search.list=2, videos.list=1, channels.list=1" in report_out
    assert "queries=2, pages=3, unique videos found=10" in report_out
    assert "videos new=4, videos updated=5, channels processed=2, items skipped=1" in report_out
    assert "RateLimitError: page 2 failed key=***" in report_out
    assert "No videos in the database yet" in report_out

    assert main(["runs", "--limit", "5"]) == 0
    runs_out = capsys.readouterr().out
    assert "Run #1 [discover] status=partial, errors=1" in runs_out
    assert "search.list=2" in runs_out


def test_runs_with_empty_history_works_offline(cli_db, capsys):
    assert main(["runs"]) == 0
    assert "No collection runs yet." in capsys.readouterr().out
    assert main(["report"]) == 0
    out = capsys.readouterr().out
    assert "LAST COLLECTION RUN" not in out
    assert "No videos in the database yet" in out


def test_discover_cli_passes_limits_and_client_retry_settings(cli_db, monkeypatch, capsys):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    fake = FakeClient()
    captured: dict[str, object] = {}

    def client_factory(api_key, **kwargs):
        captured["api_key"] = api_key
        captured.update(kwargs)
        return fake

    monkeypatch.setattr(main_module, "YouTubeClient", client_factory)

    assert main(
        [
            "discover",
            "--max-queries",
            "2",
            "--max-pages",
            "3",
            "--results-per-query",
            "7",
        ]
    ) == 0
    out = capsys.readouterr().out
    assert "Run #1 [discover] status=completed" in out
    assert "search.list=2" in out
    assert "queries=2, pages=2, unique videos found=0" in out
    assert captured["api_key"] == "test-key"
    assert captured["timeout"] == 20.0
    assert captured["max_retries"] == 3
    assert captured["base_delay"] == 0.01
    assert captured["max_delay"] == 0.1
    assert [call["query"] for call in fake.search_calls] == ["viral challenge", "AI animation"]
    assert all(call["max_results"] == 7 for call in fake.search_calls)

    with Database(sqlite_url(cli_db)) as db:
        repo = Repository(db, clock=_clock())
        run = repo.list_runs(1)[0]
        assert run["command"] == "discover"
        assert run["status"] == "completed"
        assert run["search_queries_processed"] == 2
        assert run["search_list_calls"] == 2
        assert run["search_pages_fetched"] == 2
        assert run["videos_found"] == 0


def test_channels_cli_refreshes_tracked_channels_and_prints_usage(cli_db, monkeypatch, capsys):
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-key")
    upgrade_database(sqlite_url(cli_db))
    with Database(sqlite_url(cli_db)) as db:
        repo = Repository(db, clock=_clock())
        seed_run = repo.start_run("seed")
        repo.upsert_channel(
            ChannelData("c1", title="C1", stats=ChannelStats(100, 1000, 5)),
            run_id=seed_run,
        )
        repo.finish_run(seed_run)

    fake = FakeClient(
        channels={
            "c1": {
                "id": "c1",
                "snippet": {"title": "C1 updated", "country": "US"},
                "statistics": {"subscriberCount": "150", "viewCount": "2000", "videoCount": "6"},
            }
        }
    )
    monkeypatch.setattr(main_module, "YouTubeClient", lambda api_key, **kwargs: fake)

    assert main(["channels", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert "Run #2 [channels] status=completed" in out
    assert "channels.list=1" in out
    assert "channels processed=1" in out
    assert "search.list=0" in out
    assert "videos.list=0" in out
    with Database(sqlite_url(cli_db)) as db:
        repo = Repository(db, clock=_clock())
        last = repo.list_runs(1)[0]
        assert last["command"] == "channels"
        assert last["channels_list_calls"] == 1
        assert last["search_list_calls"] == 0
        assert last["videos_list_calls"] == 0
        with db.session() as session:
            snaps = session.scalars(select(ChannelSnapshot).order_by(ChannelSnapshot.id)).all()
            assert [snap.subscriber_count for snap in snaps] == [100, 150]


def test_cli_limit_options_are_validated_by_argparse():
    parser = build_parser()
    for argv in (
        ["discover", "--max-queries", "0"],
        ["discover", "--max-queries", "101"],
        ["discover", "--max-pages", "0"],
        ["discover", "--max-pages", "51"],
        ["discover", "--results-per-query", "0"],
        ["discover", "--results-per-query", "51"],
        ["refresh", "--video-limit", "0"],
        ["refresh", "--channel-limit", "0"],
        ["channels", "--limit", "0"],
        ["report", "--limit", "0"],
        ["runs", "--limit", "0"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(argv)
        assert exc_info.value.code == 2
