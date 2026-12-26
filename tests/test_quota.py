from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from discovery.collector import (
    QuotaExceededError,
    QuotaManager,
    YouTubeClient,
    quota_day_bounds,
)
from discovery.database import ApiUsage, CollectionRun
from tests.test_youtube_api import FakeResponse, FakeSession

UTC = timezone.utc


def test_quota_day_bounds_follow_pacific_time_and_dst():
    winter_before_reset = datetime(2026, 1, 2, 7, 59, 0, tzinfo=UTC)
    start, end = quota_day_bounds(winter_before_reset)
    assert start == datetime(2026, 1, 1, 8, 0, 0, tzinfo=UTC)
    assert end == datetime(2026, 1, 2, 8, 0, 0, tzinfo=UTC)

    winter_at_reset = datetime(2026, 1, 2, 8, 0, 0, tzinfo=UTC)
    start, end = quota_day_bounds(winter_at_reset)
    assert start == datetime(2026, 1, 2, 8, 0, 0, tzinfo=UTC)
    assert end == datetime(2026, 1, 3, 8, 0, 0, tzinfo=UTC)

    summer = datetime(2026, 7, 15, 12, 0, 0, tzinfo=UTC)  # 05:00 PDT
    start, end = quota_day_bounds(summer)
    assert start == datetime(2026, 7, 15, 7, 0, 0, tzinfo=UTC)
    assert end == datetime(2026, 7, 16, 7, 0, 0, tzinfo=UTC)


def test_quota_manager_separates_search_and_general_buckets_and_persists_calls(repository):
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    run_id = repository.start_run("discover", started_at=now)
    manager = QuotaManager(
        repository,
        run_id,
        now=now,
        search_daily_limit=2,
        general_daily_limit=2,
    )

    manager.reserve("search.list")
    manager.reserve("search.list")
    assert manager.usage() == ApiUsage(search_list_calls=2, videos_list_calls=0, channels_list_calls=0)
    with pytest.raises(QuotaExceededError) as exc_info:
        manager.reserve("search.list")
    assert exc_info.value.category == "local_quota"
    assert exc_info.value.fatal is True
    assert exc_info.value.method == "search.list"
    assert "2/2" in str(exc_info.value)
    assert manager.usage().search_list_calls == 2  # blocked call is not counted

    # General bucket is independent from the search bucket.
    manager.reserve("videos.list")
    manager.reserve("channels.list")
    assert manager.usage() == ApiUsage(search_list_calls=2, videos_list_calls=1, channels_list_calls=1)
    with pytest.raises(QuotaExceededError) as exc_info:
        manager.reserve("videos.list")
    assert exc_info.value.category == "local_quota"
    assert "2/2" in str(exc_info.value)
    assert manager.usage() == ApiUsage(search_list_calls=2, videos_list_calls=1, channels_list_calls=1)

    with repository.db.session() as session:
        run = session.get(CollectionRun, run_id)
        assert run.search_list_calls == 2
        assert run.videos_list_calls == 1
        assert run.channels_list_calls == 1


def test_quota_usage_accumulates_across_runs_in_same_day_and_resets_next_pacific_day(repository):
    first_now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    run1 = repository.start_run("discover", started_at=first_now)
    manager1 = QuotaManager(repository, run1, now=first_now, search_daily_limit=3, general_daily_limit=10)
    manager1.reserve("search.list")
    manager1.reserve("search.list")

    # A second run on the same Pacific day sees the first run's usage.
    run2 = repository.start_run("discover", started_at=first_now + timedelta(hours=1))
    manager2 = QuotaManager(
        repository,
        run2,
        now=first_now + timedelta(hours=1),
        search_daily_limit=3,
        general_daily_limit=10,
    )
    assert manager2.usage().search_list_calls == 2
    manager2.reserve("search.list")
    with pytest.raises(QuotaExceededError):
        manager2.reserve("search.list")
    assert manager2.usage().search_list_calls == 3

    # 2026-01-02 08:00 UTC is midnight Pacific (PST) on January 2: a new bucket.
    next_day = datetime(2026, 1, 2, 8, 0, 0, tzinfo=UTC)
    run3 = repository.start_run("discover", started_at=next_day)
    manager3 = QuotaManager(repository, run3, now=next_day, search_daily_limit=3, general_daily_limit=10)
    assert manager3.usage() == ApiUsage()
    manager3.reserve("search.list")
    assert manager3.usage().search_list_calls == 1


def test_quota_manager_usage_excludes_previous_day_runs(repository):
    day_one = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    day_two = datetime(2026, 1, 2, 12, 0, 0, tzinfo=UTC)
    run1 = repository.start_run("discover", started_at=day_one)
    run2 = repository.start_run("discover", started_at=day_two)
    repository.increment_run_api_call(run1, "search.list")
    repository.increment_run_api_call(run1, "videos.list")
    repository.increment_run_api_call(run2, "search.list")

    start1, end1 = quota_day_bounds(day_one)
    start2, end2 = quota_day_bounds(day_two)
    assert repository.get_api_usage(start1, end1) == ApiUsage(search_list_calls=1, videos_list_calls=1, channels_list_calls=0)
    assert repository.get_api_usage(start2, end2) == ApiUsage(search_list_calls=1, videos_list_calls=0, channels_list_calls=0)


def test_retries_consume_quota_attempts_and_guard_blocks_before_extra_request(repository):
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    run_id = repository.start_run("discover", started_at=now)
    manager = QuotaManager(repository, run_id, now=now, search_daily_limit=2, general_daily_limit=10)
    session = FakeSession(
        [
            FakeResponse(503, {"error": {"message": "temporary"}}),
            FakeResponse(payload={"items": []}),
            FakeResponse(payload={"items": []}),  # must never be requested
        ]
    )
    client = YouTubeClient(
        "test-key",
        session=session,
        sleep=lambda _delay: None,
        max_retries=2,
        on_request=manager.reserve,
    )

    assert client.search_videos("q1").items == []
    assert len(session.calls) == 2
    assert manager.usage().search_list_calls == 2

    with pytest.raises(QuotaExceededError):
        client.search_videos("q2")
    assert len(session.calls) == 2  # guard stopped it before any network request
    with repository.db.session() as session_db:
        run = session_db.get(CollectionRun, run_id)
        assert run.search_list_calls == 2


def test_quota_manager_validates_arguments_and_repository_validates_method(repository):
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    run_id = repository.start_run("discover", started_at=now)
    for kwargs in (
        {"search_daily_limit": -1},
        {"general_daily_limit": -1},
        {"search_daily_limit": True},
    ):
        with pytest.raises(ValueError):
            QuotaManager(repository, run_id, now=now, **kwargs)
    manager = QuotaManager(repository, run_id, now=now)
    with pytest.raises(ValueError):
        manager.reserve("playlistItems.list")
    with pytest.raises(ValueError):
        repository.increment_run_api_call(run_id, "playlistItems.list")
    with pytest.raises(LookupError):
        repository.increment_run_api_call(99999, "search.list")
    with repository.db.session() as session:
        assert session.scalars(select(CollectionRun)).one().search_list_calls == 0
