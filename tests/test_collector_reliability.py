from __future__ import annotations

from sqlalchemy import select

from discovery.collector import (
    AuthenticationError,
    Collector,
    QuotaExceededError,
    RateLimitError,
    SearchPage,
    TransientAPIError,
    YouTubeAPIError,
)
from discovery.database import (
    Channel,
    ChannelSnapshot,
    CollectionRun,
    SearchRun,
    Video,
    VideoSearchHit,
    VideoSnapshot,
)
from tests.fakes import FakeClient
from tests.test_collector import (
    clear_seed_queries,
    full_channel,
    full_video,
    make_settings,
)

def _search_item(video_id: str) -> dict:
    return {"id": {"videoId": video_id}}


def test_quota_error_stops_run_preserves_previous_query_and_records_failure(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("ok query")
    repository.create_search_query("quota query")
    repository.create_search_query("never query")

    def search_fn(query, published_after, max_results, **kwargs):
        if query == "ok query":
            return SearchPage([_search_item("v1")], next_page_token=None)
        if query == "quota query":
            raise QuotaExceededError("quotaExceeded: daily limit", method="search.list")
        raise AssertionError("the collector must stop after quotaExceeded")

    fake = FakeClient(
        search_fn=search_fn,
        videos={"v1": full_video("v1", "c1")},
        channels={"c1": full_channel("c1")},
    )
    result = Collector(fake, repository, make_settings()).discover(max_queries=5)

    assert result["status"] == "partial"
    assert result["search_queries_processed"] == 2
    assert result["search_pages_fetched"] == 1
    assert result["videos_found"] == 1
    assert result["videos_new"] == 1
    assert result["channels_processed"] == 1
    assert result["search_list_calls"] == 2
    assert result["videos_list_calls"] == 1
    assert result["channels_list_calls"] == 1
    assert result["errors"] and "QuotaExceededError" in result["errors"][0]
    # No further calls (in particular for "never query") after quotaExceeded.
    assert fake.api_calls == ["search.list", "videos.list", "channels.list", "search.list"]
    assert [call["query"] for call in fake.search_calls] == ["ok query", "quota query"]

    with repository.db.session() as session:
        run = session.scalars(select(CollectionRun)).one()
        assert run.status == "partial"
        assert run.finished_at is not None
        assert run.search_list_calls == 2
        assert run.error and "QuotaExceededError" in run.error

        search_runs = session.scalars(select(SearchRun).order_by(SearchRun.id)).all()
        assert len(search_runs) == 2
        assert (search_runs[0].query, search_runs[0].status, search_runs[0].pages_fetched, search_runs[0].results_count) == (
            "ok query",
            "completed",
            1,
            1,
        )
        assert (search_runs[1].query, search_runs[1].status, search_runs[1].pages_fetched, search_runs[1].results_count) == (
            "quota query",
            "failed",
            0,
            0,
        )
        assert "quotaExceeded" in (search_runs[1].error or "")
        assert [hit.video_id for hit in search_runs[0].hits] == ["v1"]
        assert search_runs[1].hits == []
        assert session.query(Video).count() == 1
        assert session.query(VideoSearchHit).count() == 1


def test_fatal_quota_on_first_request_marks_run_failed(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("first query")
    repository.create_search_query("second query")

    def search_fn(query, *args, **kwargs):
        raise QuotaExceededError("quotaExceeded", method="search.list")

    fake = FakeClient(search_fn=search_fn)
    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "failed"
    assert result["search_queries_processed"] == 1
    assert result["search_list_calls"] == 1
    assert result["search_pages_fetched"] == 0
    assert result["videos_found"] == 0
    assert fake.api_calls == ["search.list"]
    assert [call["query"] for call in fake.search_calls] == ["first query"]
    with repository.db.session() as session:
        run = session.scalars(select(CollectionRun)).one()
        assert run.status == "failed"
        assert run.finished_at is not None
        search_run = session.scalars(select(SearchRun)).one()
        assert search_run.status == "failed"
        assert search_run.pages_fetched == 0
        assert session.query(Video).count() == 0


def test_nonfatal_query_error_continues_to_next_query_and_marks_partial(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("bad query")
    repository.create_search_query("good query")

    def search_fn(query, published_after, max_results, **kwargs):
        if query == "bad query":
            raise TransientAPIError("YouTube API error during search.list (HTTP 503): backend", status_code=503)
        return SearchPage([_search_item("v1")], next_page_token=None)

    fake = FakeClient(
        search_fn=search_fn,
        videos={"v1": full_video("v1", "c1")},
        channels={"c1": full_channel("c1")},
    )
    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "partial"
    assert result["search_queries_processed"] == 2
    assert result["search_pages_fetched"] == 1
    assert result["search_list_calls"] == 2
    assert result["videos_found"] == 1
    assert result["videos_new"] == 1
    assert result["channels_processed"] == 1
    assert result["videos_list_calls"] == 1
    assert result["channels_list_calls"] == 1
    assert result["items_skipped"] == 0
    assert any("TransientAPIError" in error and "503" in error for error in result["errors"])
    assert fake.api_calls == ["search.list", "search.list", "videos.list", "channels.list"]

    with repository.db.session() as session:
        runs = session.scalars(select(SearchRun).order_by(SearchRun.id)).all()
        assert [(run.query, run.status) for run in runs] == [
            ("bad query", "failed"),
            ("good query", "completed"),
        ]
        assert "TransientAPIError" in (runs[0].error or "")
        assert [hit.video_id for hit in runs[1].hits] == ["v1"]
        assert session.get(Video, "v1") is not None
        assert session.get(Channel, "c1") is not None


def test_nonfatal_error_on_second_page_keeps_first_page_data(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("paged query")
    fake = FakeClient(
        search_pages={
            "paged query": [
                SearchPage([_search_item("v1")], next_page_token="page-2"),
                RateLimitError("HTTP 429 rateLimitExceeded", status_code=429, method="search.list"),
            ]
        },
        videos={"v1": full_video("v1", "c1")},
        channels={"c1": full_channel("c1")},
    )

    result = Collector(fake, repository, make_settings()).discover(max_pages=3)

    assert result["status"] == "partial"
    assert result["search_pages_fetched"] == 1
    assert result["search_list_calls"] == 2
    assert result["videos_found"] == 1
    assert result["videos_new"] == 1
    assert any("RateLimitError" in error for error in result["errors"])
    assert fake.search_calls[1]["page_token"] == "page-2"

    with repository.db.session() as session:
        search_run = session.scalars(select(SearchRun)).one()
        assert search_run.status == "partial"
        assert search_run.pages_fetched == 1
        assert search_run.results_count == 1
        assert "RateLimitError" in (search_run.error or "")
        assert [hit.video_id for hit in search_run.hits] == ["v1"]
        assert session.get(Video, "v1") is not None


def test_fatal_error_during_channel_fetch_keeps_saved_video_hit_and_sets_partial(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("q1")
    fake = FakeClient(
        search_pages={"q1": [SearchPage([_search_item("v1")], None)]},
        videos={"v1": full_video("v1", "c1")},
        channels_fn=lambda batch: (_ for _ in ()).throw(
            QuotaExceededError("quotaExceeded during channels.list", method="channels.list")
        ),
    )

    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "partial"
    assert result["search_pages_fetched"] == 1
    assert result["videos_found"] == 1
    assert result["videos_new"] == 1
    assert result["channels_processed"] == 0
    assert result["channels_list_calls"] == 1
    assert result["errors"] and "QuotaExceededError" in result["errors"][0]
    assert fake.api_calls == ["search.list", "videos.list", "channels.list"]

    with repository.db.session() as session:
        assert session.get(Video, "v1") is not None
        assert session.get(Channel, "c1") is not None  # stub created by video upsert
        assert session.query(ChannelSnapshot).count() == 0
        assert session.query(VideoSearchHit).count() == 1
        assert session.query(VideoSnapshot).count() == 1


def test_fatal_auth_error_during_video_details_stops_without_fake_video(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("q1")
    repository.create_search_query("q2")

    def videos_fn(batch):
        raise AuthenticationError("keyInvalid", status_code=400)

    fake = FakeClient(
        search_pages={"q1": [SearchPage([_search_item("v1")], None)]},
        videos_fn=videos_fn,
    )

    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "partial"  # a search page was successfully fetched
    assert result["search_queries_processed"] == 1
    assert result["search_pages_fetched"] == 1
    assert result["videos_found"] == 1
    assert result["videos_new"] == 0
    assert result["videos_list_calls"] == 1
    assert result["channels_list_calls"] == 0
    assert result["channels_processed"] == 0
    assert result["items_skipped"] == 1
    assert any("AuthenticationError" in error for error in result["errors"])
    # q2 was not attempted after the fatal authentication error.
    assert [call["query"] for call in fake.search_calls] == ["q1"]
    assert fake.api_calls == ["search.list", "videos.list"]
    with repository.db.session() as session:
        assert session.query(Video).count() == 0
        assert session.query(VideoSearchHit).count() == 0


def test_errors_redact_api_key_in_result_search_run_and_collection_run(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("q1")
    raw_message = (
        "HTTPSConnectionPool: https://www.googleapis.com/youtube/v3/search"
        "?key=test-secret-key&q=test failed"
    )

    def search_fn(*args, **kwargs):
        raise YouTubeAPIError(raw_message)

    fake = FakeClient(search_fn=search_fn)
    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "failed"
    assert "test-secret-key" not in str(result)
    assert "key=***" in result["errors"][0]
    with repository.db.session() as session:
        run = session.scalars(select(CollectionRun)).one()
        search_run = session.scalars(select(SearchRun)).one()
        for text in (run.error or "", search_run.error or ""):
            assert "test-secret-key" not in text
            assert "key=***" in text


def test_unexpected_exception_finalizes_run_as_failed_and_is_reraised(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("q1")

    def search_fn(*args, **kwargs):
        raise RuntimeError("unexpected programming error")

    collector = Collector(FakeClient(search_fn=search_fn), repository, make_settings())
    try:
        collector.discover()
    except RuntimeError as exc:
        assert "unexpected programming error" in str(exc)
    else:
        raise AssertionError("RuntimeError must be re-raised")

    with repository.db.session() as session:
        run = session.scalars(select(CollectionRun)).one()
        assert run.status == "failed"
        assert run.finished_at is not None
        assert "RuntimeError" in (run.error or "")
        assert "unexpected programming error" in (run.error or "")


def test_quota_error_in_refresh_channels_phase_prevents_video_phase(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("seed")
    seed_client = FakeClient(
        search_pages={"seed": [SearchPage([_search_item("v1")], None)]},
        videos={"v1": full_video("v1", "c1")},
        channels={"c1": full_channel("c1")},
    )
    Collector(seed_client, repository, make_settings()).discover()
    clock.advance(minutes=20)

    def channels_fn(batch):
        raise QuotaExceededError("quotaExceeded during channels.list", method="channels.list")

    fake = FakeClient(channels_fn=channels_fn)
    result = Collector(fake, repository, make_settings()).refresh()

    assert result["command"] == "refresh"
    assert result["status"] == "failed"
    assert result["channels_list_calls"] == 1
    assert result["videos_list_calls"] == 0
    assert result["channels_processed"] == 0
    assert result["videos_updated"] == 0
    assert fake.channel_calls == [["c1"]]
    assert fake.video_calls == []
    assert fake.api_calls == ["channels.list"]  # only the failed guard-counted attempt
    with repository.db.session() as session:
        assert session.query(ChannelSnapshot).count() == 1
        assert session.query(VideoSnapshot).count() == 1
        runs = session.scalars(select(CollectionRun).order_by(CollectionRun.id)).all()
        assert [(run.command, run.status) for run in runs] == [
            ("discover", "completed"),
            ("refresh", "failed"),
        ]


def test_collector_validation_rejects_invalid_refresh_limits_before_run(repository, clock):
    collector = Collector(FakeClient(), repository, make_settings())
    for call in (
        lambda: collector.refresh(video_limit=0),
        lambda: collector.refresh(channel_limit=0),
        lambda: collector.refresh_channels(limit=0),
        lambda: collector.refresh_channels(limit=True),
    ):
        try:
            call()
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError")
    with repository.db.session() as session:
        assert session.query(CollectionRun).count() == 0
