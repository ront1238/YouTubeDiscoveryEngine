from __future__ import annotations

from datetime import datetime, timezone
from math import log10

import pytest

from discovery.analytics import build_report, preliminary_score
from discovery.database import ChannelData, ChannelStats, Repository, VideoData, VideoStats

UTC = timezone.utc


def _score_all_known():
    return preliminary_score(view_count=1000, subscriber_count=100, age_days=1.0)


def test_preliminary_score_uses_only_known_components():
    velocity = 12.0 * log10(1.0 + 1000.0)
    result = preliminary_score(view_count=1000, subscriber_count=None, age_days=1.0)
    assert result.ratio_component is None
    assert result.velocity_component == pytest.approx(velocity, abs=0.01)
    assert result.score == pytest.approx(velocity, abs=0.01)
    assert result.confidence == 0.6
    assert any("subscriber_count is unknown" in note for note in result.notes)

    zero_subs = preliminary_score(view_count=1000, subscriber_count=0, age_days=1.0)
    assert zero_subs.ratio_component is None
    assert zero_subs.score == pytest.approx(velocity, abs=0.01)
    assert zero_subs.confidence == 0.6
    assert any("subscriber_count is 0" in note for note in zero_subs.notes)


def test_preliminary_score_is_none_without_views():
    result = preliminary_score(view_count=None, subscriber_count=100, age_days=1.0)
    assert result.score is None
    assert result.confidence == 0.0
    assert result.ratio_component is None
    assert result.velocity_component is None
    assert result.views_per_day is None
    assert any("view_count is unknown" in note for note in result.notes)


def test_preliminary_score_does_not_score_undefined_velocity_for_non_positive_age():
    result = preliminary_score(view_count=1, subscriber_count=None, age_days=0.0)
    assert result.score is None
    assert result.confidence == 0.0
    assert result.velocity_component is None
    assert any("zero or negative" in note for note in result.notes)

    future = preliminary_score(view_count=1, subscriber_count=None, age_days=-1.0)
    assert future.score is None
    assert future.velocity_component is None

    ratio_only = preliminary_score(view_count=100, subscriber_count=100, age_days=0.0)
    assert ratio_only.velocity_component is None
    assert ratio_only.ratio_component == pytest.approx(20.0 * log10(2.0), abs=0.01)
    assert ratio_only.confidence == 0.4


def test_preliminary_score_with_all_known_components():
    result = _score_all_known()
    expected_ratio = 20.0 * log10(11.0)
    expected_velocity = 12.0 * log10(1001.0)
    assert result.ratio_component == pytest.approx(expected_ratio, abs=0.01)
    assert result.velocity_component == pytest.approx(expected_velocity, abs=0.01)
    assert result.score == pytest.approx(expected_ratio + expected_velocity, abs=0.02)
    assert result.confidence == 1.0
    assert result.notes == ()


def test_preliminary_score_keeps_real_zero_measurements_as_known():
    result = preliminary_score(view_count=0, subscriber_count=100, age_days=1.0)
    assert result.score == 0.0
    assert result.confidence == 1.0
    assert result.ratio_component == 0.0
    assert result.velocity_component == 0.0


def test_preliminary_score_rejects_negative_measurements():
    with pytest.raises(ValueError):
        preliminary_score(view_count=-1, subscriber_count=100, age_days=1.0)
    with pytest.raises(ValueError):
        preliminary_score(view_count=100, subscriber_count=-1, age_days=1.0)


def test_report_uses_latest_channel_snapshot_and_latest_video_snapshot(repository, clock):
    run1 = repository.start_run("discover")
    repository.upsert_channel(
        ChannelData("c1", title="Channel Old", stats=ChannelStats(500, 5000, 10)),
        run_id=run1,
    )
    repository.upsert_video(
        VideoData(
            "v1",
            channel_id="c1",
            channel_title="Old title copied at discovery",
            title="Video title",
            published_at=datetime(2025, 12, 31, 12, 0, tzinfo=UTC),
            video_url="https://www.youtube.com/watch?v=v1",
            stats=VideoStats(1000, 100, 10),
        ),
        run_id=run1,
    )

    clock.advance(minutes=20)
    run2 = repository.start_run("refresh")
    repository.upsert_channel(
        ChannelData("c1", title="Channel New", stats=ChannelStats(1000, 9000, 12)),
        run_id=run2,
    )
    repository.upsert_video(
        VideoData(
            "v1",
            channel_id="c1",
            channel_title="Old title copied at discovery",
            stats=VideoStats(2000, 200, 20),
        ),
        run_id=run2,
    )

    rows = build_report(repository, now=clock.current, limit=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["subs"] == 1000
    assert row["views"] == 2000
    assert row["likes"] == 200
    assert row["comments"] == 20
    assert row["channel_title"] == "Channel New"
    assert row["title"] == "Video title"
    assert row["url"] == "https://www.youtube.com/watch?v=v1"
    assert row["confidence"] == 1.0
    assert row["score"] is not None
    assert row["age_days"] == pytest.approx(1.0 + 20.0 / 1440.0, abs=1e-6)
    assert row["score"] == pytest.approx(
        20.0 * log10(1.0 + 2000.0 / 1000.0)
        + 12.0 * log10(1.0 + 2000.0 / (1.0 + 20.0 / 1440.0)),
        abs=0.02,
    )


def test_report_handles_missing_statistics_without_fake_zeros(repository, clock):
    run1 = repository.start_run("discover")
    repository.upsert_channel(ChannelData("c1", title="Known Channel", stats=None), run_id=run1)
    repository.upsert_video(
        VideoData(
            "v_unknown",
            channel_id="c1",
            title="No stats yet",
            published_at=datetime(2025, 12, 31, 12, 0, tzinfo=UTC),
            stats=None,
        ),
        run_id=run1,
    )
    repository.upsert_video(
        VideoData(
            "v_scored",
            channel_id="c1",
            title="Scored",
            published_at=datetime(2025, 12, 31, 12, 0, tzinfo=UTC),
            stats=VideoStats(1000, None, None),
        ),
        run_id=run1,
    )

    rows = build_report(repository, now=clock.current, limit=10)
    assert [row["video_id"] for row in rows] == ["v_scored", "v_unknown"]

    unknown = rows[1]
    assert unknown["views"] is None
    assert unknown["likes"] is None
    assert unknown["comments"] is None
    assert unknown["subs"] is None
    assert unknown["score"] is None
    assert unknown["confidence"] == 0.0
    assert unknown["channel_title"] == "Known Channel"
    assert any("view_count is unknown" in note for note in unknown["notes"])

    scored = rows[0]
    assert scored["views"] == 1000
    assert scored["subs"] is None
    assert scored["ratio_component"] is None
    assert scored["score"] == pytest.approx(12.0 * log10(1001.0), abs=0.01)
    assert scored["confidence"] == 0.6


def test_report_normalizes_naive_timestamps_and_now(database, clock):
    repo = Repository(database, clock=clock)
    run_id = repo.start_run("discover")
    repo.upsert_channel(ChannelData("c1", stats=ChannelStats(100, 1000, 5)), run_id=run_id)
    repo.upsert_video(
        VideoData(
            "v1",
            channel_id="c1",
            title="Naive timestamp",
            published_at=datetime(2025, 12, 31, 12, 0, 0),
            stats=VideoStats(100, 10, 1),
        ),
        run_id=run_id,
    )

    rows = build_report(repo, now=datetime(2026, 1, 1, 12, 0, 0), limit=10)
    assert len(rows) == 1
    assert rows[0]["age_days"] == pytest.approx(1.0, abs=1e-6)
    assert rows[0]["confidence"] == 1.0


def test_report_validates_limit(repository):
    for bad_limit in (0, -1, True):
        with pytest.raises(ValueError):
            build_report(repository, limit=bad_limit)
