from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from discovery.collector import Collector, SearchPage
from discovery.config import Settings
from discovery.database import (
    Channel,
    ChannelData,
    ChannelSnapshot,
    ChannelStats,
    CollectionRun,
    SearchRun,
    Video,
    VideoSearchHit,
    VideoSnapshot,
)
from discovery.database.repository import Repository
from tests.fakes import FakeClient

UTC = timezone.utc
_OMIT = object()
_BUILD_STATS = object()


def make_settings(**overrides) -> Settings:
    defaults = {
        "_env_file": None,
        "youtube_api_key": "test-key",
        "max_search_queries": 6,
        "max_pages_per_query": 2,
        "max_results_per_query": 25,
        "lookback_days": 14,
        "refresh_video_limit": 500,
        "channel_refresh_limit": 500,
        "database_path": "unused.db",
        "snapshot_dedup_minutes": 15,
        "search_daily_limit": 100,
        "general_daily_limit": 10000,
        "short_max_seconds": 180,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def clear_seed_queries(repository: Repository) -> None:
    for query in repository.list_search_queries():
        repository.delete_search_query(query["id"])


def stats(*, view=_OMIT, like=_OMIT, comment=_OMIT) -> dict:
    result = {}
    if view is not _OMIT:
        result["viewCount"] = str(view)
    if like is not _OMIT:
        result["likeCount"] = str(like)
    if comment is not _OMIT:
        result["commentCount"] = str(comment)
    return result


def video_item(
    video_id="v1",
    channel_id="c1",
    *,
    video_stats=_OMIT,
    title="Video title",
    description="Video description",
    duration="PT5M",
    published_at="2025-12-31T23:30:00-02:00",
    language="en",
    audio_language="en-US",
    category_id="27",
    tags=("tag-one", "tag-two"),
    topic_categories=("https://en.wikipedia.org/wiki/Technology",),
    caption="true",
    definition="hd",
    licensed=True,
    embeddable=True,
    live="none",
    channel_title="Channel title",
) -> dict:
    snippet = {
        "channelId": channel_id,
        "channelTitle": channel_title,
        "title": title,
        "description": description,
        "publishedAt": published_at,
        "categoryId": category_id,
        "liveBroadcastContent": live,
    }
    if language is not _OMIT and language is not None:
        snippet["defaultLanguage"] = language
    if audio_language is not _OMIT and audio_language is not None:
        snippet["defaultAudioLanguage"] = audio_language
    if tags is not _OMIT and tags is not None:
        snippet["tags"] = list(tags)
    if category_id is None:
        snippet.pop("categoryId", None)
    content_details = {}
    if duration is not _OMIT and duration is not None:
        content_details["duration"] = duration
    if caption is not _OMIT and caption is not None:
        content_details["caption"] = caption
    if definition is not _OMIT and definition is not None:
        content_details["definition"] = definition
    if licensed is not _OMIT and licensed is not None:
        content_details["licensedContent"] = licensed
    if embeddable is not _OMIT and embeddable is not None:
        content_details["embeddable"] = embeddable
    item = {"id": video_id, "snippet": snippet, "contentDetails": content_details}
    if video_stats is not _OMIT:
        item["statistics"] = video_stats
    if topic_categories is not _OMIT and topic_categories is not None:
        item["topicDetails"] = {"topicCategories": list(topic_categories)}
    return item


def channel_item(
    channel_id="c1",
    *,
    title="Channel title",
    subscriber=500,
    total_views=5000,
    video_count=12,
    hidden=False,
    channel_stats=_BUILD_STATS,
    country="US",
    published_at="2020-01-01T00:00:00Z",
) -> dict:
    snippet = {"title": title, "publishedAt": published_at}
    if country is not None:
        snippet["country"] = country
    item = {"id": channel_id, "snippet": snippet}
    if channel_stats is _OMIT:
        pass
    elif channel_stats is not _BUILD_STATS:
        item["statistics"] = channel_stats
    else:
        stats_object: dict[str, object] = {}
        if subscriber is not _OMIT and not hidden:
            stats_object["subscriberCount"] = str(subscriber)
        if hidden:
            stats_object["hiddenSubscriberCount"] = True
        if total_views is not _OMIT:
            stats_object["viewCount"] = str(total_views)
        if video_count is not _OMIT:
            stats_object["videoCount"] = str(video_count)
        item["statistics"] = stats_object
    return item


def full_video(video_id="v1", channel_id="c1", **overrides) -> dict:
    overrides.setdefault("video_stats", stats(view=1000, like=100, comment=10))
    return video_item(video_id, channel_id, **overrides)


def full_channel(channel_id="c1", **overrides) -> dict:
    overrides.setdefault("subscriber", 500)
    overrides.setdefault("total_views", 5000)
    overrides.setdefault("video_count", 12)
    return channel_item(channel_id, **overrides)


def test_discover_paginates_persists_metadata_hits_and_run_accounting(repository, clock):
    clear_seed_queries(repository)
    query_id = repository.create_search_query(
        "ai tools",
        language="en",
        region="US",
        published_within_days=7,
        order="viewCount",
        category_id="28",
        content_type="any",
    )
    fake = FakeClient(
        search_pages={
            "ai tools": [
                SearchPage(
                    items=[
                        {"id": {"kind": "youtube#video", "videoId": "v1"}},
                        {"id": {"kind": "youtube#video", "videoId": "v2"}},
                    ],
                    next_page_token="page-2",
                ),
                SearchPage(
                    items=[
                        {"id": {"kind": "youtube#video", "videoId": "v2"}},
                        {"id": {"kind": "youtube#video", "videoId": "v3"}},
                    ],
                    next_page_token=None,
                ),
            ]
        },
        videos={
            "v1": full_video("v1", "c1"),
            "v2": video_item("v2", "c1", video_stats=stats(view=50)),
            "v3": video_item("v3", "c2", video_stats=_OMIT, title="Third"),
        },
        channels={
            "c1": full_channel("c1", hidden=True),
            "c2": full_channel("c2", subscriber=700, total_views=9000, video_count=30),
        },
    )

    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "completed"
    assert result["errors"] == []
    assert result["search_list_calls"] == 2
    assert result["videos_list_calls"] == 1
    assert result["channels_list_calls"] == 1
    assert result["search_queries_processed"] == 1
    assert result["search_pages_fetched"] == 2
    assert result["videos_found"] == 3
    assert result["videos_new"] == 3
    assert result["videos_updated"] == 0
    assert result["channels_processed"] == 2
    assert result["items_skipped"] == 0

    assert [call["query"] for call in fake.search_calls] == ["ai tools", "ai tools"]
    first_call, second_call = fake.search_calls
    assert first_call["page_token"] is None
    assert second_call["page_token"] == "page-2"
    assert first_call["max_results"] == 25
    assert first_call["language"] == "en"
    assert first_call["region"] == "US"
    assert first_call["order"] == "viewCount"
    assert first_call["category_id"] == "28"
    assert first_call["content_type"] == "any"
    assert first_call["published_after"] == clock.current - timedelta(days=7)
    assert fake.video_calls == [["v1", "v2", "v3"]]
    assert fake.channel_calls == [["c1", "c2"]]

    with repository.db.session() as session:
        run = session.scalars(select(CollectionRun)).one()
        assert run.command == "discover"
        assert run.status == "completed"
        assert run.error is None
        assert run.search_list_calls == 2
        assert run.videos_list_calls == 1
        assert run.channels_list_calls == 1
        assert run.search_queries_processed == 1
        assert run.search_pages_fetched == 2
        assert run.videos_found == 3
        assert run.videos_new == 3
        assert run.videos_updated == 0
        assert run.channels_processed == 2
        assert run.items_skipped == 0

        search_runs = session.scalars(select(SearchRun)).all()
        assert len(search_runs) == 1
        search_run = search_runs[0]
        assert search_run.query == "ai tools"
        assert search_run.search_query_id == query_id
        assert search_run.collection_run_id == run.id
        assert search_run.pages_fetched == 2
        assert search_run.results_count == 4
        assert search_run.status == "completed"
        assert search_run.error is None
        assert search_run.search_query.phrase == "ai tools"

        hits = session.scalars(select(VideoSearchHit).order_by(VideoSearchHit.id)).all()
        assert {(hit.video_id, hit.position, hit.page_number) for hit in hits} == {
            ("v1", 1, 1),
            ("v2", 2, 1),
            ("v3", 4, 2),
        }
        assert all(hit.search_run_id == search_run.id for hit in hits)

        video = session.get(Video, "v1")
        assert video.title == "Video title"
        assert video.description == "Video description"
        assert video.video_url == "https://www.youtube.com/watch?v=v1"
        assert video.duration == "PT5M"
        assert video.duration_seconds == 300
        assert video.format == "long_form"
        assert video.format_is_estimate is True
        assert video.default_language == "en"
        assert video.default_audio_language == "en-US"
        assert video.category_id == "27"
        assert video.live_broadcast_content == "none"
        assert video.definition == "hd"
        assert video.has_captions is True
        assert video.licensed_content is True
        assert video.embeddable is True
        assert video.tags == ["tag-one", "tag-two"]
        assert video.topic_categories == ["https://en.wikipedia.org/wiki/Technology"]
        assert video.published_at == datetime(2026, 1, 1, 1, 30, tzinfo=UTC)
        assert video.published_at.tzinfo is UTC

        snapshots = {
            snapshot.video_id: snapshot
            for snapshot in session.scalars(select(VideoSnapshot)).all()
        }
        assert set(snapshots) == {"v1", "v2"}
        assert (snapshots["v1"].view_count, snapshots["v1"].like_count, snapshots["v1"].comment_count) == (1000, 100, 10)
        assert (snapshots["v2"].view_count, snapshots["v2"].like_count, snapshots["v2"].comment_count) == (50, None, None)

        # v3 had no statistics block: the video is stored, but no false-zero snapshot.
        assert session.get(Video, "v3") is not None
        assert "v3" not in snapshots

        channel_snapshots = {
            snapshot.channel_id: snapshot
            for snapshot in session.scalars(select(ChannelSnapshot)).all()
        }
        assert set(channel_snapshots) == {"c1", "c2"}
        assert channel_snapshots["c1"].subscriber_count is None
        assert (channel_snapshots["c1"].total_views, channel_snapshots["c1"].video_count) == (5000, 12)
        assert (channel_snapshots["c2"].subscriber_count, channel_snapshots["c2"].total_views, channel_snapshots["c2"].video_count) == (700, 9000, 30)


def test_discover_multiple_queries_dedups_video_but_keeps_all_search_hits(repository, clock):
    clear_seed_queries(repository)
    q1 = repository.create_search_query("alpha query")
    q2 = repository.create_search_query("beta query", region="DE", language="de")
    fake = FakeClient(
        search_pages={
            "alpha query": [
                SearchPage(
                    [
                        {"id": {"videoId": "v1"}},
                        {"id": {"videoId": "v2"}},
                    ]
                )
            ],
            "beta query": [
                SearchPage(
                    [
                        {"id": {"videoId": "v2"}},
                        {"id": {"videoId": "v3"}},
                    ]
                )
            ],
        },
        videos={
            "v1": full_video("v1", "c1"),
            "v2": full_video("v2", "c1"),
            "v3": full_video("v3", "c1"),
        },
        channels={"c1": full_channel("c1")},
    )

    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "completed"
    assert result["search_list_calls"] == 2
    assert result["videos_list_calls"] == 2
    assert result["channels_list_calls"] == 1
    assert result["search_queries_processed"] == 2
    assert result["search_pages_fetched"] == 2
    assert result["videos_found"] == 3
    assert result["videos_new"] == 3
    assert result["videos_updated"] == 0
    assert result["channels_processed"] == 1
    assert fake.video_calls == [["v1", "v2"], ["v3"]]
    assert fake.channel_calls == [["c1"]]
    assert fake.search_calls[1]["language"] == "de"
    assert fake.search_calls[1]["region"] == "DE"

    with repository.db.session() as session:
        search_runs = session.scalars(select(SearchRun).order_by(SearchRun.id)).all()
        assert [run.search_query_id for run in search_runs] == [q1, q2]
        first_hits = {(h.video_id, h.position) for h in search_runs[0].hits}
        second_hits = {(h.video_id, h.position) for h in search_runs[1].hits}
        assert first_hits == {("v1", 1), ("v2", 2)}
        assert second_hits == {("v2", 1), ("v3", 2)}
        assert session.query(VideoSearchHit).count() == 4
        assert session.query(Video).count() == 3
        assert session.query(VideoSnapshot).count() == 3
        assert session.query(ChannelSnapshot).count() == 1


def test_discover_respects_limits_content_type_filter_and_boundary_duration(repository, clock):
    clear_seed_queries(repository)
    q_short = repository.create_search_query("short query", content_type="short_candidate")
    q_long = repository.create_search_query("long query", content_type="long_form")
    repository.create_search_query("never runs")
    fake = FakeClient(
        search_pages={
            "short query": [
                SearchPage(
                    [
                        {"id": {"videoId": "s1"}},
                        {"id": {"videoId": "l1"}},
                        {"id": {"videoId": "u1"}},
                    ],
                    next_page_token="short-page-2",
                )
            ],
            "long query": [
                SearchPage(
                    [
                        {"id": {"videoId": "s2"}},
                        {"id": {"videoId": "l1"}},
                        {"id": {"videoId": "u1"}},
                    ]
                )
            ],
            "never runs": [SearchPage([{"id": {"videoId": "never"}}])],
        },
        videos={
            "s1": video_item("s1", "c1", duration="PT30S"),
            "s2": video_item("s2", "c1", duration="PT180S"),
            "l1": video_item("l1", "c1", duration="PT181S"),
            "u1": video_item("u1", "c1", duration=_OMIT),
        },
        channels={"c1": full_channel("c1")},
    )

    result = Collector(fake, repository, make_settings()).discover(max_queries=2, max_pages=1)

    assert result["status"] == "completed"
    assert result["search_list_calls"] == 2
    assert result["search_pages_fetched"] == 2
    assert result["search_queries_processed"] == 2
    assert result["videos_found"] == 4
    assert result["videos_new"] == 2
    assert result["videos_updated"] == 0
    assert result["videos_list_calls"] == 2
    assert result["channels_list_calls"] == 1
    assert result["items_skipped"] == 4
    assert [call["query"] for call in fake.search_calls] == ["short query", "long query"]
    assert fake.search_calls[0]["content_type"] == "short_candidate"
    assert fake.search_calls[1]["content_type"] == "long_form"
    assert fake.video_calls == [["s1", "l1", "u1"], ["s2"]]
    # No extra page request was made after max_pages=1, and l1 was not fetched twice.
    assert fake.search_calls[0]["page_token"] is None
    assert fake.channel_calls == [["c1"]]

    with repository.db.session() as session:
        videos = {v.video_id: v for v in session.scalars(select(Video)).all()}
        assert set(videos) == {"s1", "l1"}
        assert videos["s1"].duration_seconds == 30
        assert videos["s1"].format == "short_candidate"
        assert videos["s1"].format_is_estimate is True
        assert videos["l1"].duration_seconds == 181
        assert videos["l1"].format == "long_form"
        assert videos["l1"].format_is_estimate is True

        search_runs = session.scalars(select(SearchRun).order_by(SearchRun.id)).all()
        assert [(r.search_query_id, r.pages_fetched, r.results_count, r.status) for r in search_runs] == [
            (q_short, 1, 3, "completed"),
            (q_long, 1, 3, "completed"),
        ]
        hits = {(r.search_query_id, hit.video_id) for r in search_runs for hit in r.hits}
        assert hits == {(q_short, "s1"), (q_long, "l1")}
        assert len(fake.search_calls) == 2  # "never runs" was excluded by max_queries


def test_discover_batches_video_and_channel_details_by_50(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("batch query")
    video_ids = [f"v{index:02d}" for index in range(51)]
    channel_ids = [f"c{index:02d}" for index in range(51)]
    fake = FakeClient(
        search_pages={
            "batch query": [
                SearchPage([{"id": {"videoId": video_id}} for video_id in video_ids], None)
            ]
        },
        videos={
            video_id: full_video(video_id, channel_ids[index])
            for index, video_id in enumerate(video_ids)
        },
        channels={
            channel_id: full_channel(channel_id, subscriber=100 + index)
            for index, channel_id in enumerate(channel_ids)
        },
    )

    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "completed"
    assert result["videos_found"] == 51
    assert result["videos_new"] == 51
    assert result["channels_processed"] == 51
    assert result["videos_list_calls"] == 2
    assert result["channels_list_calls"] == 2
    assert [len(batch) for batch in fake.video_calls] == [50, 1]
    assert [len(batch) for batch in fake.channel_calls] == [50, 1]
    assert fake.video_calls[0] == video_ids[:50]
    assert fake.video_calls[1] == [video_ids[50]]
    assert fake.channel_calls[0] == channel_ids[:50]
    assert fake.channel_calls[1] == [channel_ids[50]]
    with repository.db.session() as session:
        assert session.query(Video).count() == 51
        assert session.query(VideoSnapshot).count() == 51
        assert session.query(Channel).count() == 51
        assert session.query(ChannelSnapshot).count() == 51
        assert session.query(VideoSearchHit).count() == 51


def test_discover_empty_results_completes_without_detail_calls(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("empty query")
    fake = FakeClient(search_pages={"empty query": [SearchPage([], None)]})

    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "completed"
    assert result["errors"] == []
    assert result["search_list_calls"] == 1
    assert result["videos_list_calls"] == 0
    assert result["channels_list_calls"] == 0
    assert result["search_queries_processed"] == 1
    assert result["search_pages_fetched"] == 1
    assert result["videos_found"] == 0
    assert result["videos_new"] == 0
    assert fake.video_calls == []
    assert fake.channel_calls == []
    with repository.db.session() as session:
        search_run = session.scalars(select(SearchRun)).one()
        assert (search_run.results_count, search_run.pages_fetched, search_run.status) == (0, 1, "completed")


def test_discover_repeated_next_page_token_stops_with_partial_status(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("loop query")
    fake = FakeClient(
        search_pages={
            "loop query": [
                SearchPage([{"id": {"videoId": "v1"}}], next_page_token="same-token"),
                SearchPage([{"id": {"videoId": "v2"}}], next_page_token="same-token"),
                SearchPage([{"id": {"videoId": "v3"}}], next_page_token=None),
            ]
        },
        videos={"v1": full_video("v1"), "v2": full_video("v2"), "v3": full_video("v3")},
        channels={"c1": full_channel()},
    )

    result = Collector(fake, repository, make_settings()).discover(max_pages=5)

    assert result["status"] == "partial"
    assert result["search_list_calls"] == 2
    assert result["search_pages_fetched"] == 2
    assert result["videos_found"] == 2
    assert result["videos_new"] == 2
    assert any("repeated nextPageToken" in error for error in result["errors"])
    with repository.db.session() as session:
        search_run = session.scalars(select(SearchRun)).one()
        assert search_run.status == "partial"
        assert search_run.pages_fetched == 2
        assert search_run.results_count == 2
        assert "repeated nextPageToken" in (search_run.error or "")
        assert {hit.video_id for hit in search_run.hits} == {"v1", "v2"}
        assert session.query(Video).count() == 2


def test_discover_missing_videos_and_channels_are_skipped_without_losing_other_data(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("missing query")
    fake = FakeClient(
        search_pages={
            "missing query": [
                SearchPage(
                    [
                        {"id": {"videoId": "v1"}},
                        {"id": {"videoId": "gone"}},
                        {"id": {"videoId": "v2"}},
                    ]
                )
            ]
        },
        videos={"v1": full_video("v1", "c1"), "v2": full_video("v2", "c_ghost")},
        channels={"c1": full_channel("c1")},
    )

    result = Collector(fake, repository, make_settings()).discover()

    assert result["status"] == "completed"
    assert result["errors"] == []
    assert result["videos_found"] == 3
    assert result["videos_new"] == 2
    assert result["channels_processed"] == 1
    assert result["items_skipped"] == 2
    assert fake.video_calls == [["v1", "gone", "v2"]]
    assert fake.channel_calls == [["c1", "c_ghost"]]

    with repository.db.session() as session:
        assert session.get(Video, "gone") is None
        assert {v.video_id for v in session.scalars(select(Video)).all()} == {"v1", "v2"}
        ghost = session.get(Channel, "c_ghost")
        assert ghost is not None
        assert ghost.title == "Channel title"
        assert ghost.tracked is True
        channel_snaps = session.scalars(select(ChannelSnapshot)).all()
        assert {s.channel_id for s in channel_snaps} == {"c1"}
        hits = session.scalars(select(VideoSearchHit)).all()
        assert {hit.video_id for hit in hits} == {"v1", "v2"}


def test_repeated_discover_dedups_snapshots_then_records_after_15_minutes(repository, clock, capsys):
    clear_seed_queries(repository)
    repository.create_search_query("history query")
    clock.set(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))

    def client():
        return FakeClient(
            search_pages={"history query": [SearchPage([{"id": {"videoId": "v1"}}])]},
            videos={"v1": full_video("v1")},
            channels={"c1": full_channel()},
        )

    first = Collector(client(), repository, make_settings()).discover()
    clock.advance(minutes=5)
    second = Collector(client(), repository, make_settings()).discover()
    clock.advance(minutes=10)  # 15 minutes after the first recorded snapshot
    third = Collector(client(), repository, make_settings()).discover()
    capsys.readouterr()

    assert [first["status"], second["status"], third["status"]] == [
        "completed",
        "completed",
        "completed",
    ]
    assert [first["videos_updated"], second["videos_updated"], third["videos_updated"]] == [0, 1, 1]
    with repository.db.session() as session:
        runs = session.scalars(select(CollectionRun).order_by(CollectionRun.id)).all()
        video_snaps = session.scalars(select(VideoSnapshot).order_by(VideoSnapshot.id)).all()
        channel_snaps = session.scalars(select(ChannelSnapshot).order_by(ChannelSnapshot.id)).all()
        assert [run.status for run in runs] == ["completed"] * 3
        assert [run.search_list_calls for run in runs] == [1, 1, 1]
        assert len(video_snaps) == 2
        assert len(channel_snaps) == 2
        assert [snap.captured_at.strftime("%H:%M") for snap in video_snaps] == ["12:00", "12:15"]
        assert [snap.captured_at.strftime("%H:%M") for snap in channel_snaps] == ["12:00", "12:15"]
        assert [snap.run_id for snap in video_snaps] == [runs[0].id, runs[2].id]
        assert [snap.run_id for snap in channel_snaps] == [runs[0].id, runs[2].id]
        assert session.query(Video).count() == 1
        assert session.query(Channel).count() == 1
        assert session.query(VideoSearchHit).count() == 3


def test_incomplete_and_absent_statistics_never_erase_history_or_create_false_snapshots(
    repository, clock
):
    clear_seed_queries(repository)
    repository.create_search_query("partial query")
    clock.set(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))

    def client(video, channel):
        return FakeClient(
            search_pages={"partial query": [SearchPage([{"id": {"videoId": "v1"}}])]},
            videos={"v1": video},
            channels={"c1": channel},
        )

    first = Collector(
        client(full_video("v1"), full_channel("c1")), repository, make_settings()
    ).discover()
    assert first["status"] == "completed"

    clock.advance(minutes=20)
    partial_video = video_item(
        "v1",
        "c1",
        video_stats=stats(view=2000),
        title="Updated title",
        description=_OMIT,
        language=_OMIT,
        audio_language=_OMIT,
        category_id=None,
    )
    partial_channel = channel_item(
        "c1",
        title="Channel renamed",
        hidden=True,
        subscriber=_OMIT,
        total_views=7000,
        video_count=_OMIT,
        country=None,
    )
    second = Collector(
        client(partial_video, partial_channel), repository, make_settings()
    ).discover()
    assert second["status"] == "completed"

    clock.advance(minutes=20)
    absent_video = video_item("v1", "c1", video_stats=_OMIT, title="Third title", description=_OMIT, language=_OMIT)
    absent_channel = channel_item("c1", title="Channel renamed again", channel_stats=_OMIT, country=None)
    third = Collector(
        client(absent_video, absent_channel), repository, make_settings()
    ).discover()
    assert third["status"] == "completed"

    with repository.db.session() as session:
        video_snaps = session.scalars(select(VideoSnapshot).order_by(VideoSnapshot.id)).all()
        channel_snaps = session.scalars(select(ChannelSnapshot).order_by(ChannelSnapshot.id)).all()
        assert len(video_snaps) == 2
        assert len(channel_snaps) == 2

        assert (video_snaps[0].view_count, video_snaps[0].like_count, video_snaps[0].comment_count) == (1000, 100, 10)
        assert (video_snaps[1].view_count, video_snaps[1].like_count, video_snaps[1].comment_count) == (2000, None, None)
        assert all(snap.view_count is not None for snap in video_snaps)

        assert (channel_snaps[0].subscriber_count, channel_snaps[0].total_views, channel_snaps[0].video_count) == (500, 5000, 12)
        assert (channel_snaps[1].subscriber_count, channel_snaps[1].total_views, channel_snaps[1].video_count) == (None, 7000, None)

        video = session.get(Video, "v1")
        assert video.title == "Third title"
        assert video.description == "Video description"
        assert video.channel_title == "Channel title"
        assert video.default_language == "en"
        assert video.default_audio_language == "en-US"
        assert video.category_id == "27"
        assert video.duration == "PT5M"
        assert video.duration_seconds == 300
        assert video.format == "long_form"
        channel = session.get(Channel, "c1")
        assert channel.title == "Channel renamed again"
        assert channel.country == "US"
        assert channel.published_at.tzinfo is UTC
        assert [run.status for run in session.scalars(select(CollectionRun).order_by(CollectionRun.id)).all()] == ["completed"] * 3


def test_refresh_updates_known_channels_and_videos_without_searches(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("refresh query")
    clock.set(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    setup_client = FakeClient(
        search_pages={"refresh query": [SearchPage([{"id": {"videoId": "v1"}}])]},
        videos={"v1": full_video("v1")},
        channels={"c1": full_channel("c1")},
    )
    assert Collector(setup_client, repository, make_settings()).discover()["status"] == "completed"

    clock.advance(minutes=20)
    updated_client = FakeClient(
        videos={
            "v1": video_item(
                "v1",
                "c1",
                video_stats=stats(view=3000, like=350, comment=45),
                duration="PT30S",
            )
        },
        channels={"c1": channel_item("c1", subscriber=600, total_views=9000, video_count=13)},
    )
    result = Collector(updated_client, repository, make_settings()).refresh()

    assert result["command"] == "refresh"
    assert result["status"] == "completed"
    assert result["errors"] == []
    assert result["search_list_calls"] == 0
    assert result["videos_list_calls"] == 1
    assert result["channels_list_calls"] == 1
    assert result["videos_found"] == 0
    assert result["videos_new"] == 0
    assert result["videos_updated"] == 1
    assert result["channels_processed"] == 1
    assert result["items_skipped"] == 0
    assert updated_client.search_calls == []
    assert updated_client.video_calls == [["v1"]]
    assert updated_client.channel_calls == [["c1"]]

    with repository.db.session() as session:
        runs = session.scalars(select(CollectionRun).order_by(CollectionRun.id)).all()
        assert [(run.command, run.status) for run in runs] == [
            ("discover", "completed"),
            ("refresh", "completed"),
        ]
        video_snaps = session.scalars(select(VideoSnapshot).order_by(VideoSnapshot.id)).all()
        channel_snaps = session.scalars(select(ChannelSnapshot).order_by(ChannelSnapshot.id)).all()
        assert [(s.view_count, s.like_count, s.comment_count) for s in video_snaps] == [
            (1000, 100, 10),
            (3000, 350, 45),
        ]
        assert [(s.subscriber_count, s.total_views, s.video_count) for s in channel_snaps] == [
            (500, 5000, 12),
            (600, 9000, 13),
        ]
        assert video_snaps[1].run_id == runs[1].id
        assert channel_snaps[1].run_id == runs[1].id
        assert session.get(Video, "v1").duration_seconds == 30
        assert session.get(Video, "v1").format == "short_candidate"
        assert session.query(VideoSnapshot).count() == 2


def test_channels_command_updates_only_tracked_channels_and_respects_oldest_first_limit(repository, clock):
    clock.set(datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC))
    setup_run = repository.start_run("seed", started_at=clock.current)
    for index, channel_id in enumerate(("c1", "c2", "c3")):
        clock.advance(minutes=1)
        repository.upsert_channel(
            ChannelData(
                channel_id,
                title=f"Channel {channel_id}",
                stats=ChannelStats(100, 1000, 5),
            ),
            run_id=setup_run,
        )
    repository.finish_run(setup_run)
    assert repository.set_channel_tracked("c3", False) is True

    clock.advance(minutes=30)
    updated_channels = {
        cid: channel_item(cid, subscriber=200, total_views=3000, video_count=9)
        for cid in ("c1", "c2", "c3")
    }
    first_client = FakeClient(channels=updated_channels)
    settings = make_settings()
    first = Collector(first_client, repository, settings).refresh_channels(limit=1)

    assert first["command"] == "channels"
    assert first["status"] == "completed"
    assert first["search_list_calls"] == 0
    assert first["videos_list_calls"] == 0
    assert first["channels_list_calls"] == 1
    assert first["channels_processed"] == 1
    assert first["videos_found"] == 0
    assert first_client.channel_calls == [["c1"]]
    assert first_client.video_calls == []
    assert first_client.search_calls == []

    second_client = FakeClient(channels=updated_channels)
    second = Collector(second_client, repository, settings).refresh_channels(limit=10)
    assert second["status"] == "completed"
    assert second["channels_list_calls"] == 1
    assert second["channels_processed"] == 2
    assert second_client.channel_calls == [["c2", "c1"]]

    with repository.db.session() as session:
        snapshots = session.scalars(select(ChannelSnapshot).order_by(ChannelSnapshot.channel_id, ChannelSnapshot.id)).all()
        by_channel = {}
        for snapshot in snapshots:
            by_channel.setdefault(snapshot.channel_id, []).append(snapshot.subscriber_count)
        # The second `channels` call happens immediately: c1 has identical values
        # within the 15-minute dedup interval, so no duplicate snapshot is added.
        assert by_channel["c1"] == [100, 200]
        assert by_channel["c2"] == [100, 200]
        assert by_channel["c3"] == [100]  # untracked channel never refreshed


def test_refresh_missing_channels_and_videos_counted_as_skipped(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("seed query")
    seed_client = FakeClient(
        search_pages={"seed query": [SearchPage([{"id": {"videoId": "v1"}}])]},
        videos={"v1": full_video("v1")},
        channels={"c1": full_channel("c1")},
    )
    Collector(seed_client, repository, make_settings()).discover()
    clock.advance(minutes=20)

    missing_client = FakeClient(videos={}, channels={})
    result = Collector(missing_client, repository, make_settings()).refresh()
    assert result["status"] == "completed"
    assert result["errors"] == []
    assert result["videos_updated"] == 0
    assert result["channels_processed"] == 0
    assert result["items_skipped"] == 2
    with repository.db.session() as session:
        assert session.query(VideoSnapshot).count() == 1
        assert session.query(ChannelSnapshot).count() == 1


def test_discover_with_no_active_queries_is_completed_with_zeroes(repository, clock):
    clear_seed_queries(repository)
    result = Collector(FakeClient(), repository, make_settings()).discover()
    assert result["status"] == "completed"
    assert result["search_queries_processed"] == 0
    assert result["search_list_calls"] == 0
    assert result["videos_found"] == 0


def test_discover_with_local_search_quota_zero_stops_before_request(repository, clock):
    clear_seed_queries(repository)
    repository.create_search_query("q1")
    repository.create_search_query("q2")
    fake = FakeClient(search_pages={"q1": [SearchPage([{"id": {"videoId": "v1"}}])]})

    result = Collector(fake, repository, make_settings(search_daily_limit=0)).discover()

    assert result["status"] == "failed"
    assert result["search_queries_processed"] == 1
    assert result["search_list_calls"] == 0
    assert result["search_pages_fetched"] == 0
    assert result["videos_found"] == 0
    assert result["errors"] and "Local quota guard" in result["errors"][0]
    assert fake.api_calls == []
    # The guard raised before the fake client recorded a sent request.
    assert fake.search_calls == []
    with repository.db.session() as session:
        search_run = session.scalars(select(SearchRun)).one()
        assert search_run.query == "q1"
        assert search_run.status == "failed"
        assert search_run.pages_fetched == 0
        assert "Local quota guard" in (search_run.error or "")
        assert session.query(Video).count() == 0


def test_validation_of_discover_overrides_happens_before_run_creation(repository, clock):
    collector = Collector(FakeClient(), repository, make_settings())
    for kwargs in (
        {"max_queries": 0},
        {"max_queries": 101},
        {"max_pages": 0},
        {"max_pages": 51},
        {"results_per_query": 0},
        {"results_per_query": 51},
        {"max_queries": True},
    ):
        try:
            collector.discover(**kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {kwargs}")
    with repository.db.session() as session:
        assert session.query(CollectionRun).count() == 0
