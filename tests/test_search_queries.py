from __future__ import annotations

import pytest
from sqlalchemy import select

from discovery.database import (
    ChannelData,
    ChannelStats,
    SearchHit,
    SearchRun,
    VideoData,
    VideoSearchHit,
    VideoStats,
    normalize_search_query,
)

def test_migration_seeds_twelve_active_default_profiles(repository):
    queries = repository.list_search_queries()
    assert len(queries) == 12
    assert queries[0]["phrase"] == "viral challenge"
    assert all(row["active"] is True for row in queries)
    assert all(row["language"] == "en" for row in queries)
    assert all(row["order"] == "date" for row in queries)
    assert all(row["content_type"] == "any" for row in queries)
    assert all(row["region"] is None for row in queries)
    active = repository.get_active_search_queries(limit=3)
    assert [spec.phrase for spec in active] == [row["phrase"] for row in queries[:3]]
    assert active[0].id == queries[0]["id"]


def test_create_search_query_normalizes_fields_and_persists_them(repository, clock):
    query_id = repository.create_search_query(
        "  AI   animation  ",
        language="EN",
        region="us",
        published_within_days=7,
        order="view_count",
        category_id=" 28 ",
        content_type="SHORT_CANDIDATE",
        active=True,
    )
    row = repository.get_search_query(query_id)
    assert row is not None
    assert row["phrase"] == "AI animation"
    assert row["language"] == "en"
    assert row["region"] == "US"
    assert row["published_within_days"] == 7
    assert row["order"] == "viewCount"
    assert row["category_id"] == "28"
    assert row["content_type"] == "short_candidate"
    assert row["active"] is True
    assert row["created_at"] == clock.current
    assert row["updated_at"] == clock.current

    specs = repository.get_active_search_queries()
    created = [spec for spec in specs if spec.id == query_id][0]
    assert created.phrase == "AI animation"
    assert created.order == "viewCount"
    assert created.content_type == "short_candidate"

    alias_id = repository.create_search_query(
        "video count order",
        order="video_count",
        language="pt-br",
        region="br",
        active=False,
    )
    alias = repository.get_search_query(alias_id)
    assert alias["order"] == "videoCount"
    assert alias["language"] == "pt-br"
    assert alias["region"] == "BR"
    assert alias["active"] is False
    assert alias_id not in {spec.id for spec in repository.get_active_search_queries()}


def test_update_disable_enable_and_delete_search_query(repository, clock):
    query_id = repository.create_search_query("old phrase", language="en", region="US")
    clock.advance(minutes=5)

    assert repository.update_search_query(
        query_id,
        {"phrase": "new phrase", "language": None, "region": None, "published_within_days": 30},
    ) is True
    row = repository.get_search_query(query_id)
    assert row["phrase"] == "new phrase"
    assert row["language"] is None
    assert row["region"] is None
    assert row["published_within_days"] == 30
    assert row["updated_at"] == clock.current

    assert repository.update_search_query(query_id, {}) is False
    assert repository.set_search_query_active(query_id, False) is True
    assert repository.get_search_query(query_id)["active"] is False
    assert query_id not in {spec.id for spec in repository.get_active_search_queries()}
    assert repository.set_search_query_active(query_id, True) is True
    assert query_id in {spec.id for spec in repository.get_active_search_queries()}

    with pytest.raises(LookupError):
        repository.update_search_query(999999, {"phrase": "x"})
    with pytest.raises(ValueError):
        repository.update_search_query(query_id, {"unknown": 1})
    with pytest.raises(ValueError):
        repository.update_search_query(query_id, {"region": "USA"})
    assert repository.get_search_query(query_id)["region"] is None  # failed edit is atomic
    assert repository.set_search_query_active(999999, True) is False

    assert repository.delete_search_query(query_id) is True
    assert repository.get_search_query(query_id) is None
    assert repository.delete_search_query(query_id) is False


def test_deleting_search_profile_keeps_run_history_hits_and_query_text(repository, clock):
    query_id = repository.create_search_query("keep history", language="en")
    run_id = repository.start_run("discover")
    video = VideoData("v1", channel_id="c1", title="Video", stats=VideoStats(10, 1, 0))
    repository.upsert_video(video, run_id=run_id)
    search_run_id = repository.add_search_run(
        "keep history",
        1,
        run_id=run_id,
        search_query_id=query_id,
        pages_fetched=1,
        status="completed",
    )
    assert repository.add_video_search_hits(search_run_id, [SearchHit("v1", position=1, page_number=1)]) == 1

    assert repository.delete_search_query(query_id) is True

    with repository.db.session() as session:
        search_run = session.get(SearchRun, search_run_id)
        assert search_run is not None
        assert search_run.query == "keep history"
        assert search_run.search_query_id is None
        hits = session.scalars(select(VideoSearchHit)).all()
        assert len(hits) == 1
        assert hits[0].search_run_id == search_run_id
        assert hits[0].video_id == "v1"


@pytest.mark.parametrize(
    "overrides",
    [
        {"phrase": ""},
        {"phrase": "   "},
        {"phrase": "x" * 501},
        {"language": "english"},
        {"region": "USA"},
        {"region": "U1"},
        {"published_within_days": 0},
        {"published_within_days": -1},
        {"published_within_days": 3651},
        {"published_within_days": "soon"},
        {"order": "newest"},
        {"category_id": "abc"},
        {"category_id": "12a"},
        {"content_type": "shorts"},
        {"active": "yes"},
    ],
)
def test_search_query_validation_rejects_invalid_values(overrides):
    values = {"phrase": "valid phrase", "order": "date", "content_type": "any", "active": True}
    values.update(overrides)
    with pytest.raises((ValueError, TypeError)):
        normalize_search_query(**values)


def test_normalize_search_query_accepts_explicit_none_and_empty_optionals():
    values = normalize_search_query(
        phrase="  cats   dogs ",
        language="",
        region="  ",
        published_within_days=None,
        order="relevance",
        category_id=None,
        content_type="long_form",
        active=False,
    )
    assert values == {
        "phrase": "cats dogs",
        "language": None,
        "region": None,
        "published_within_days": None,
        "order": "relevance",
        "category_id": None,
        "content_type": "long_form",
        "active": False,
    }


def test_search_run_and_hits_repository_validation_and_deduplication(repository, clock):
    query_id = repository.create_search_query("hit query")
    run_id = repository.start_run("discover")
    repository.upsert_video(VideoData("v1", channel_id="c1", title="V1", stats=VideoStats(10, 1, 0)), run_id=run_id)
    repository.upsert_video(VideoData("v2", channel_id="c1", title="V2", stats=VideoStats(10, 1, 0)), run_id=run_id)

    search_run_id = repository.add_search_run(
        "hit query",
        2,
        run_id=run_id,
        search_query_id=query_id,
        pages_fetched=2,
        status="partial",
        error="page 2 failed",
        searched_at=clock.current,
    )
    inserted = repository.add_video_search_hits(
        search_run_id,
        [
            SearchHit("v1", position=1, page_number=1),
            SearchHit("v1", position=9, page_number=2),  # duplicate video keeps first hit
            SearchHit("missing-video", position=2, page_number=1),  # unknown video skipped
            SearchHit("v2", position=3, page_number=2),
        ],
    )
    assert inserted == 2
    assert repository.add_video_search_hits(search_run_id, [SearchHit("v1")]) == 0
    assert repository.add_video_search_hits(search_run_id, []) == 0

    with repository.db.session() as session:
        search_run = session.get(SearchRun, search_run_id)
        assert search_run.pages_fetched == 2
        assert search_run.status == "partial"
        assert search_run.error == "page 2 failed"
        assert search_run.search_query_id == query_id
        rows = session.scalars(select(VideoSearchHit).order_by(VideoSearchHit.id)).all()
        assert [(row.video_id, row.position, row.page_number) for row in rows] == [
            ("v1", 1, 1),
            ("v2", 3, 2),
        ]

    with pytest.raises(LookupError):
        repository.add_search_run("q", 0, run_id=run_id, search_query_id=99999)
    with pytest.raises(LookupError):
        repository.add_video_search_hits(99999, [SearchHit("v1")])
    with pytest.raises(ValueError):
        repository.add_search_run("q", -1, run_id=run_id)
    with pytest.raises(ValueError):
        repository.add_search_run("q", 0, run_id=run_id, pages_fetched=-1)
    with pytest.raises(ValueError):
        repository.add_search_run("q", 0, run_id=run_id, status="weird")
    with pytest.raises(ValueError):
        repository.add_video_search_hits(search_run_id, [SearchHit("v1", position=0)])
    with pytest.raises(TypeError):
        repository.add_video_search_hits(search_run_id, ["v1"])  # type: ignore[list-item]


def test_tracked_channel_selection_and_limit_validation(repository, clock):
    assert repository.get_channel_ids() == []
    run_id = repository.start_run("seed")
    for index, channel_id in enumerate(("c-late", "c-early", "c-untracked")):
        clock.advance(minutes=1)
        repository.upsert_channel(
            ChannelData(channel_id, title=channel_id, stats=ChannelStats(10, 100, 1)),
            run_id=run_id,
        )
    repository.set_channel_tracked("c-untracked", False)
    clock.advance(minutes=1)
    repository.upsert_channel(
        ChannelData("c-late", title="c-late refreshed", stats=ChannelStats(11, 110, 1)),
        run_id=run_id,
    )

    assert repository.get_channel_ids(limit=10) == ["c-early", "c-late"]
    assert repository.get_channel_ids(limit=1) == ["c-early"]
    assert repository.get_channel_ids(limit=10, tracked_only=False) == ["c-early", "c-late", "c-untracked"]
    assert repository.get_existing_video_ids([]) == set()
    with pytest.raises(ValueError):
        repository.get_channel_ids(limit=0)
    assert repository.set_channel_tracked("missing", True) is False


def test_repository_run_usage_and_listing(repository, clock):
    run1 = repository.start_run("discover", started_at=clock.current)
    repository.increment_run_api_call(run1, "search.list")
    repository.increment_run_api_call(run1, "videos.list")
    repository.finish_run(run1, status="partial", error="one page failed")
    clock.advance(minutes=1)
    run2 = repository.start_run("channels", started_at=clock.current)
    repository.increment_run_api_call(run2, "channels.list")
    repository.finish_run(run2)

    runs = repository.list_runs(limit=10)
    assert [run["id"] for run in runs] == [run2, run1]
    assert runs[1]["search_list_calls"] == 1
    assert runs[1]["videos_list_calls"] == 1
    assert runs[1]["channels_list_calls"] == 0
    assert runs[1]["status"] == "partial"
    assert runs[1]["error"] == "one page failed"
    assert runs[0]["channels_list_calls"] == 1
    assert repository.get_run(99999) is None
    with pytest.raises(ValueError):
        repository.list_runs(limit=0)
