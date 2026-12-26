from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from discovery.database import (
    AnalyticsRun,
    Channel,
    ChannelData,
    ChannelMetadataSnapshot,
    ChannelSnapshot,
    Opportunity,
    OpportunityRun,
    OpportunityScoreHistory,
    TrendRun,
    VideoMetadataSnapshot,
    VideoSnapshot,
)
from discovery.opportunities import OpportunityConfig, OpportunityEngine
from tests.test_trends_engine import add_seeded_video, seed_ai_group

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
DAYS = (1.0, 2.0, 3.0, 8.0, 9.0, 10.0)


def seed_rich_ai_dataset(repository, clock, as_of: datetime, capture_at: datetime, *, prefix: str = ""):
    """18 similar long-form videos, 6 per channel, 2 snapshots each.

    - c1 and c2 have known recent channel creation dates -> verified_new.
    - c3 has an old creation date and 30k subscriber snapshot -> small_channel.
    - Each channel has one strong outlier publication vs its own baseline.
    - 3 publications per channel are in the current 7d window and 3 in the
      previous 7d window, so history windows are populated.
    """

    channel_specs = {
        "c1": {
            "subscriber_count": 20_000,
            "published_at": as_of - timedelta(days=45),
            "created_at": as_of - timedelta(days=40),
        },
        "c2": {
            "subscriber_count": 25_000,
            "published_at": as_of - timedelta(days=60),
            "created_at": as_of - timedelta(days=50),
        },
        "c3": {
            "subscriber_count": 30_000,
            "published_at": as_of - timedelta(days=1200),
            "created_at": as_of - timedelta(days=400),
        },
    }
    with repository.db.session() as session:
        for channel_id, spec in channel_specs.items():
            session.add(
                Channel(
                    channel_id=channel_id,
                    title=f"Channel {channel_id}",
                    published_at=spec["published_at"],
                    tracked=True,
                    created_at=spec["created_at"],
                    updated_at=spec["created_at"],
                )
            )
            session.add(
                ChannelMetadataSnapshot(
                    channel_id=channel_id,
                    run_id=None,
                    captured_at=capture_at,
                    title=f"Channel {channel_id}",
                    published_at=spec["published_at"],
                    country=None,
                )
            )

    specs: list[dict[str, object]] = []
    for channel_id in channel_specs:
        for j in range(6):
            video_id = f"{prefix}{channel_id}v{j}"
            title = f"AI Tools for Teachers Lesson {j}"
            published_at = as_of - timedelta(days=DAYS[j])
            latest_views = 50_000 if j == 5 else 100 + j * 20
            previous_views = int(latest_views * 0.8)
            add_seeded_video(
                repository,
                clock,
                video_id,
                channel_id,
                title=title,
                tags=("ai", "education"),
                published_at=published_at,
                capture_at=capture_at,
                latest_views=latest_views,
                previous_views=previous_views,
                video_format="long_form",
                language="en",
                category_id="27",
            )
            specs.append(
                {
                    "video_id": video_id,
                    "channel_id": channel_id,
                    "title": title,
                    "published_at": published_at,
                    "latest_views": latest_views,
                    "previous_views": previous_views,
                }
            )

    with repository.db.session() as session:
        for channel_id, spec in channel_specs.items():
            session.add(
                ChannelSnapshot(
                    channel_id=channel_id,
                    run_id=None,
                    captured_at=capture_at,
                    subscriber_count=spec["subscriber_count"],
                    total_views=1_000_000,
                    video_count=100,
                )
            )
    return specs


def latest_ids(repository) -> dict[str, set[int]]:
    with repository.db.session() as session:
        return {
            "video_snapshots": set(session.scalars(select(VideoSnapshot.id)).all()),
            "metadata_snapshots": set(
                session.scalars(select(VideoMetadataSnapshot.id)).all()
            ),
            "channel_snapshots": set(session.scalars(select(ChannelSnapshot.id)).all()),
            "channel_metadata_snapshots": set(
                session.scalars(select(ChannelMetadataSnapshot.id)).all()
            ),
        }


def test_engine_scores_persists_provenance_and_exposes_component_details(repository, clock):
    as_of = AS_OF
    capture_at = as_of - timedelta(hours=1)
    seed_rich_ai_dataset(repository, clock, as_of, capture_at)
    ids_before = latest_ids(repository)
    with repository.db.session() as session:
        raw_video_snapshot_count = session.query(VideoSnapshot).count()
        raw_metadata_count = session.query(VideoMetadataSnapshot).count()

    clock.set(as_of)
    engine = OpportunityEngine(repository)
    config = OpportunityConfig()
    result = engine.calculate(as_of=as_of, config=config)

    assert result.reused_existing is False
    assert result.as_of == as_of
    assert result.calculated_at == as_of
    assert result.algorithm_version == "stage5-opportunities-v1"
    assert result.trend_run_id is not None
    assert result.analytics_run_id is not None
    assert result.trends_evaluated == 1
    assert result.opportunities_count == 1
    assert len(result.rows) == 1

    row = result.rows[0]
    assert row["category"] in {"exceptional", "high", "moderate", "low", "insufficient_data"}
    assert row["category"] != "insufficient_data"
    assert isinstance(row["opportunity_score"], float)
    assert 0.0 <= row["opportunity_score"] <= 100.0
    assert isinstance(row["potential_score"], float)
    assert 0.0 <= row["potential_score"] <= 100.0
    assert 0.0 <= row["evidence_confidence"] <= 100.0
    assert row["evidence_confidence"] > 70.0
    assert row["trend_id"] in result.trend_ids
    components = row["components"]
    assert set(components) == {
        "trend_momentum",
        "competition_level",
        "newcomer_success",
        "entry_accessibility",
        "market_stability",
        "data_confidence",
    }
    assert all(components[name] is not None for name in components)
    assert all(0.0 <= components[name] <= 100.0 for name in components if components[name] is not None)

    explanation = row["explanation"]
    assert explanation["algorithm_version"] == "stage5-opportunities-v1"
    assert explanation["opportunity_score"] == row["opportunity_score"]
    assert explanation["potential_score"] == row["potential_score"]
    assert explanation["evidence_confidence"] == row["evidence_confidence"]
    assert explanation["weights_declared"]["trend_momentum"] == pytest.approx(0.20)
    assert explanation["weights_declared"]["competition_level"] == pytest.approx(0.20)
    assert explanation["weights_declared"]["newcomer_success"] == pytest.approx(0.20)
    assert explanation["weights_declared"]["entry_accessibility"] == pytest.approx(0.15)
    assert explanation["weights_declared"]["market_stability"] == pytest.approx(0.10)
    assert explanation["weights_declared"]["data_confidence"] == pytest.approx(0.15)
    # Reconstruct the blended score from persisted normalized components and used weights.
    used = explanation["weights_used"]
    reconstructed = sum(float(components[name]) * float(used[name]) for name in used)
    assert row["opportunity_score"] == pytest.approx(reconstructed, abs=0.02)

    raw = row["raw_metrics"]
    competition = raw["competition_analysis"]
    assert competition["channel_count"] == 3
    assert competition["video_count"] == 18
    assert competition["small_channels_count"] == 1
    assert competition["verified_new_channels_count"] == 2
    assert competition["top3_publication_share"] == pytest.approx(1.0)
    assert competition["top3_views_share"] == pytest.approx(1.0)
    assert competition["hhi_views_normalized"] is not None
    for channel in competition["channels"]:
        assert channel["subscriber_count"] in {20_000, 25_000, 30_000}
        assert channel["channel_snapshot_id"] is not None

    newcomer = raw["newcomer_analysis"]
    assert newcomer["category_counts"] == {
        "verified_new": 2,
        "small_channel": 1,
        "recently_observed": 0,
        "unknown": 0,
    }
    assert newcomer["categories"]["verified_new"]["channels"] == 2
    assert newcomer["categories"]["verified_new"]["videos"] == 12
    assert newcomer["categories"]["small_channel"]["channels"] == 1
    assert newcomer["categories"]["small_channel"]["videos"] == 6
    assert newcomer["categories"]["verified_new"]["outlier_videos"] >= 1
    assert newcomer["categories"]["small_channel"]["outlier_videos"] >= 1
    assert newcomer["categories"]["unknown"]["channels"] == 0
    assert set(newcomer["classifications"]) == {"c1", "c2", "c3"}
    assert newcomer["classifications"]["c1"]["category"] == "verified_new"
    assert newcomer["classifications"]["c2"]["category"] == "verified_new"
    assert newcomer["classifications"]["c3"]["category"] == "small_channel"

    entry = raw["entry_accessibility"]
    assert entry["production_complexity"] == "unknown"
    assert "production_complexity_unknown" in entry["limitations"]
    assert "production_cost_not_inferred_from_title_or_tags" in entry["limitations"]
    assert entry["format_distribution"]["long_form"] == 18

    confidence = raw["data_confidence"]
    assert confidence["confidence_score"] == pytest.approx(row["evidence_confidence"] / 100.0)
    assert confidence["reasons"] == []
    assert confidence["inputs"]["total_view_observations"] == 36

    # Provenance sets contain only historical input IDs.
    assert set(result.metadata_snapshot_ids) == ids_before["metadata_snapshots"]
    assert set(result.snapshot_ids) <= ids_before["video_snapshots"]
    assert len(result.snapshot_ids) > 0
    assert set(result.channel_snapshot_ids) == ids_before["channel_snapshots"]
    assert set(result.channel_metadata_snapshot_ids) == ids_before["channel_metadata_snapshots"]
    assert set(result.trend_ids) == {row["trend_id"]}

    with repository.db.session() as session:
        run = session.scalars(select(OpportunityRun)).one()
        assert run.run_key == result.run_key and len(run.run_key) == 64
        assert run.as_of == as_of
        assert run.calculated_at == as_of
        assert run.algorithm_version == "stage5-opportunities-v1"
        assert run.trend_run_id == result.trend_run_id
        assert run.analytics_run_id == result.analytics_run_id
        assert run.parameters["weight_trend_momentum"] == pytest.approx(0.20)
        assert run.parameters["small_channel_max_subscribers"] == 100_000
        assert run.input_fingerprint and len(run.input_fingerprint) == 64
        assert run.trends_evaluated == 1 and run.opportunities_count == 1
        assert run.status == "completed"
        assert run.limitations["notes"]
        assert set(run.channel_metadata_snapshot_ids) == ids_before[
            "channel_metadata_snapshots"
        ]

        opportunity = session.scalars(select(Opportunity)).one()
        assert opportunity.opportunity_run_id == run.id
        assert opportunity.trend_id == row["trend_id"]
        assert opportunity.trend_key == row["trend_key"]
        assert opportunity.category == row["category"]
        assert opportunity.opportunity_score == row["opportunity_score"]
        assert opportunity.potential_score == row["potential_score"]
        assert opportunity.evidence_confidence == row["evidence_confidence"]
        assert opportunity.components == components
        assert opportunity.weights == row["weights"]
        assert opportunity.raw_metrics == raw

        history = session.scalars(select(OpportunityScoreHistory)).one()
        assert history.opportunity_id == opportunity.id
        assert history.opportunity_run_id == run.id
        assert history.trend_id == opportunity.trend_id
        assert history.trend_key == opportunity.trend_key
        assert history.trend_run_id == result.trend_run_id
        assert history.as_of == as_of
        assert history.calculated_at == as_of
        assert history.algorithm_version == "stage5-opportunities-v1"
        assert history.opportunity_score == opportunity.opportunity_score
        assert history.potential_score == opportunity.potential_score
        assert history.evidence_confidence == opportunity.evidence_confidence
        assert history.category == opportunity.category
        assert history.components == components
        assert history.weights == row["weights"]
        assert history.explanation == row["explanation"]
        # Raw snapshots and metadata are untouched by Opportunity Engine.
        assert session.query(VideoSnapshot).count() == raw_video_snapshot_count
        assert session.query(VideoMetadataSnapshot).count() == raw_metadata_count
        opportunity_id = int(opportunity.id)

    detail = engine.get_opportunity_detail(opportunity_id)
    assert detail is not None
    assert detail["opportunity_id"] == opportunity_id
    assert detail["as_of"] == as_of
    assert detail["algorithm_version"] == "stage5-opportunities-v1"
    assert detail["trend_run_id"] == result.trend_run_id
    assert detail["analytics_run_id"] == result.analytics_run_id
    assert detail["snapshot_ids"] == result.snapshot_ids
    assert detail["metadata_snapshot_ids"] == result.metadata_snapshot_ids
    assert detail["channel_snapshot_ids"] == result.channel_snapshot_ids
    assert detail["channel_metadata_snapshot_ids"] == result.channel_metadata_snapshot_ids
    assert len(detail["score_history"]) == 1
    assert detail["score_history"][0]["opportunity_score"] == row["opportunity_score"]
    assert "competition_analysis" in detail["raw_metrics"]
    assert "newcomer_analysis" in detail["raw_metrics"]
    assert engine.get_opportunity_detail(999_999) is None


def test_repeated_calculation_with_same_inputs_is_idempotent(repository, clock):
    as_of = AS_OF
    capture_at = as_of - timedelta(hours=1)
    seed_rich_ai_dataset(repository, clock, as_of, capture_at)
    clock.set(as_of)
    engine = OpportunityEngine(repository)

    first = engine.calculate(as_of=as_of, config=OpportunityConfig())
    clock.advance(minutes=5)
    second = engine.calculate(as_of=as_of, config=OpportunityConfig())

    assert first.reused_existing is False
    assert second.reused_existing is True
    assert second.run_id == first.run_id
    assert second.run_key == first.run_key
    assert second.calculated_at == first.calculated_at
    assert second.rows[0]["opportunity_id"] == first.rows[0]["opportunity_id"]
    assert second.rows[0]["opportunity_score"] == first.rows[0]["opportunity_score"]
    assert second.rows[0]["potential_score"] == first.rows[0]["potential_score"]
    assert second.rows[0]["evidence_confidence"] == first.rows[0]["evidence_confidence"]
    with repository.db.session() as session:
        assert session.query(OpportunityRun).count() == 1
        assert session.query(TrendRun).count() == 1
        assert session.query(AnalyticsRun).count() == 1
        assert session.query(Opportunity).count() == 1
        assert session.query(OpportunityScoreHistory).count() == 1

    # Different parameters create a separate reproducible run, reusing the trend run.
    stricter = engine.calculate(
        as_of=as_of,
        config=OpportunityConfig(small_channel_max_subscribers=1_000),
    )
    assert stricter.reused_existing is False
    assert stricter.run_id != first.run_id
    assert stricter.run_key != first.run_key
    assert stricter.opportunities_count == 1
    stricter_row = stricter.rows[0]
    assert stricter_row["raw_metrics"]["newcomer_analysis"]["category_counts"]["small_channel"] == 0
    assert stricter_row["raw_metrics"]["newcomer_analysis"]["category_counts"]["unknown"] == 1
    with repository.db.session() as session:
        assert session.query(OpportunityRun).count() == 2
        assert session.query(TrendRun).count() == 1
        assert session.query(AnalyticsRun).count() == 1
        assert session.query(Opportunity).count() == 2
        assert session.query(OpportunityScoreHistory).count() == 2


def test_historical_as_of_excludes_future_videos_snapshots_metadata_and_channel_snapshots(
    repository, clock
):
    t1 = AS_OF
    capture1 = t1 - timedelta(hours=1)
    t2 = t1 + timedelta(hours=2)
    specs = seed_rich_ai_dataset(repository, clock, t1, capture1, prefix="h")
    old_ids = latest_ids(repository)
    spec_by_id = {item["video_id"]: item for item in specs}
    with repository.db.session() as session:
        c1_old_snapshot_count = (
            session.query(ChannelSnapshot).filter_by(channel_id="c1").count()
        )

    # Future changes after t1:
    # 1. New huge view snapshot for an existing video (same metadata).
    first = spec_by_id["hc1v0"]
    add_seeded_video(
        repository,
        clock,
        "hc1v0",
        "c1",
        title=str(first["title"]),
        tags=("ai", "education"),
        published_at=first["published_at"],
        capture_at=t2,
        latest_views=9_999_999,
        video_format="long_form",
        language="en",
        category_id="27",
    )
    # 2. Future metadata version: hc2v0 changes topic, tags and format after t1.
    second = spec_by_id["hc2v0"]
    add_seeded_video(
        repository,
        clock,
        "hc2v0",
        "c2",
        title="Cooking Pasta Dinner",
        tags=("pasta", "cooking"),
        published_at=second["published_at"],
        capture_at=t2,
        latest_views=9_999_999,
        video_format="short_candidate",
        language="it",
        category_id="26",
    )
    # 3. Future video published after t1 in the same topic on a new channel.
    add_seeded_video(
        repository,
        clock,
        "hfuture",
        "cfuture",
        title="AI Tools for Learning",
        tags=("ai", "education"),
        published_at=t1 + timedelta(hours=1),
        capture_at=t2,
        latest_views=60_000,
        previous_views=50_000,
        video_format="long_form",
        language="en",
        category_id="27",
    )
    # 4. Future channel snapshot for c1 with a much lower subscriber count.
    with repository.db.session() as session:
        session.add(
            ChannelSnapshot(
                channel_id="c1",
                run_id=None,
                captured_at=t2,
                subscriber_count=5,
                total_views=999_999_999,
                video_count=1,
            )
        )
    future_ids = latest_ids(repository)
    assert future_ids["video_snapshots"] - old_ids["video_snapshots"]
    assert future_ids["metadata_snapshots"] - old_ids["metadata_snapshots"]
    assert future_ids["channel_snapshots"] - old_ids["channel_snapshots"]
    future_video_snapshot_ids = future_ids["video_snapshots"] - old_ids["video_snapshots"]
    future_metadata_ids = future_ids["metadata_snapshots"] - old_ids["metadata_snapshots"]
    future_channel_snapshot_ids = future_ids["channel_snapshots"] - old_ids["channel_snapshots"]

    clock.set(t2 + timedelta(hours=1))
    engine = OpportunityEngine(repository)
    historical = engine.calculate(as_of=t1, config=OpportunityConfig())

    assert historical.reused_existing is False
    assert historical.as_of == t1
    assert historical.calculated_at == t2 + timedelta(hours=1)
    assert historical.opportunities_count == 1
    row = historical.rows[0]
    raw = row["raw_metrics"]

    # No future inputs are visible in provenance or in computed metrics.
    assert set(historical.snapshot_ids) <= old_ids["video_snapshots"]
    assert set(historical.metadata_snapshot_ids) <= old_ids["metadata_snapshots"]
    assert set(historical.channel_snapshot_ids) <= old_ids["channel_snapshots"]
    assert not (set(historical.snapshot_ids) & future_video_snapshot_ids)
    assert not (set(historical.metadata_snapshot_ids) & future_metadata_ids)
    assert not (set(historical.channel_snapshot_ids) & future_channel_snapshot_ids)
    assert set(historical.channel_metadata_snapshot_ids) <= old_ids["channel_metadata_snapshots"]
    assert "hfuture" not in raw["newcomer_analysis"]["classifications"]
    assert "cfuture" not in raw["newcomer_analysis"]["classifications"]

    competition = raw["competition_analysis"]
    assert competition["video_count"] == 18
    assert competition["channel_count"] == 3
    c1_row = [item for item in competition["channels"] if item["channel_id"] == "c1"][0]
    assert c1_row["subscriber_count"] == 20_000
    assert c1_row["total_channel_views"] == 1_000_000
    # Future topic/format metadata for hc2v0 is not used.
    entry = raw["entry_accessibility"]
    assert entry["format_distribution"] == {
        "short_candidate": 0,
        "long_form": 18,
        "unknown": 0,
    }
    assert raw["newcomer_analysis"]["category_counts"]["verified_new"] == 2
    assert raw["newcomer_analysis"]["category_counts"]["small_channel"] == 1
    confidence = raw["data_confidence"]
    assert confidence["inputs"]["total_view_observations"] == 36
    assert all(
        item not in future_video_snapshot_ids
        for item in confidence["inputs"]["observed_snapshot_ids"]
    )
    # No future latest views leaked into competition median (normal values only).
    assert competition["median_views_per_video"] == pytest.approx(150.0)
    expected_period_views = (
        3 * sum(
            [int((100 + j * 20) * 0.2) for j in range(5)] + [50_000 - 40_000]
        )
    ) * 720.0
    assert competition["views_window_days"] == 30
    assert competition["period_views_method_counts"] == {
        "normalized_partial_span": 18
    }
    assert competition["views_distribution"]["total_period_views"] == pytest.approx(
        expected_period_views, rel=1e-6
    )

    # Repeating the historical cutoff after future data exists reuses the run.
    repeated = engine.calculate(as_of=t1, config=OpportunityConfig())
    assert repeated.reused_existing is True
    assert repeated.run_id == historical.run_id
    assert repeated.rows[0]["opportunity_score"] == row["opportunity_score"]
    with repository.db.session() as session:
        assert session.query(OpportunityRun).count() == 1
        assert session.query(TrendRun).count() == 1
        assert session.query(Opportunity).count() == 1

    # Current calculation sees the later data and creates a separate run.
    current = engine.calculate(as_of=t2 + timedelta(hours=1), config=OpportunityConfig())
    assert current.run_id != historical.run_id
    assert current.reused_existing is False
    assert current.as_of == t2 + timedelta(hours=1)
    assert any(
        snapshot_id in future_video_snapshot_ids for snapshot_id in current.snapshot_ids
    )
    with repository.db.session() as session:
        old_opportunity = session.get(Opportunity, int(row["opportunity_id"]))
        assert old_opportunity is not None
        assert old_opportunity.opportunity_score == row["opportunity_score"]
        old_history = session.scalars(
            select(OpportunityScoreHistory).where(
                OpportunityScoreHistory.opportunity_id == int(row["opportunity_id"])
            )
        ).one()
        assert old_history.as_of == t1
        assert old_history.opportunity_score == row["opportunity_score"]
        assert session.query(OpportunityRun).count() == 2
        assert c1_old_snapshot_count == 1


def test_opportunity_score_history_tracks_changes_for_same_trend_key(repository, clock):
    t1 = AS_OF
    capture1 = t1 - timedelta(hours=1)
    t2 = t1 + timedelta(days=1)
    seed_rich_ai_dataset(repository, clock, t1, capture1, prefix="s")
    clock.set(t1)
    engine = OpportunityEngine(repository)
    config = OpportunityConfig()

    first = engine.calculate(as_of=t1, config=config)
    assert first.opportunities_count == 1
    first_row = first.rows[0]
    first_trend_key = first_row["trend_key"]
    first_opportunity_id = int(first_row["opportunity_id"])

    # Day later: more views for each video (same metadata) and a new channel snapshot.
    with repository.db.session() as session:
        for snapshot in session.scalars(select(VideoSnapshot)).all():
            if snapshot.captured_at <= capture1:
                session.add(
                    VideoSnapshot(
                        video_id=snapshot.video_id,
                        captured_at=t2,
                        view_count=(snapshot.view_count or 0) + (5000 if snapshot.view_count and snapshot.view_count >= 40000 else 250),
                    )
                )
        session.add(
            ChannelSnapshot(
                channel_id="c1",
                run_id=None,
                captured_at=t2,
                subscriber_count=24_000,
                total_views=1_200_000,
                video_count=110,
            )
        )
    clock.set(t2)
    second = engine.calculate(as_of=t2, config=config)
    assert second.reused_existing is False
    assert second.run_id != first.run_id
    assert second.opportunities_count == 1
    second_row = second.rows[0]
    assert second_row["trend_key"] == first_trend_key
    assert int(second_row["opportunity_id"]) != first_opportunity_id
    # New channel snapshot is included in the new run but not the old one.
    assert len(second.channel_snapshot_ids) > len(first.channel_snapshot_ids)
    assert set(first.channel_snapshot_ids) < set(second.channel_snapshot_ids)
    c1_new = {
        item["subscriber_count"]: item
        for item in second_row["raw_metrics"]["competition_analysis"]["channels"]
        if item["channel_id"] == "c1"
    }
    assert 24_000 in c1_new
    assert c1_new[24_000]["subscriber_growth_abs"] == 4_000

    detail_first = engine.get_opportunity_detail(first_opportunity_id)
    detail_second = engine.get_opportunity_detail(int(second_row["opportunity_id"]))
    assert detail_first is not None and detail_second is not None
    for detail in (detail_first, detail_second):
        history = detail["score_history"]
        assert len(history) == 2
        assert [item["as_of"] for item in history] == [t1, t2]
        assert history[0]["opportunity_score"] == first_row["opportunity_score"]
        assert history[0]["category"] == first_row["category"]
        assert history[1]["opportunity_score"] == second_row["opportunity_score"]
        assert history[1]["category"] == second_row["category"]
    # Historical record remains immutable.
    with repository.db.session() as session:
        assert session.query(OpportunityRun).count() == 2
        assert session.query(Opportunity).count() == 2
        assert session.query(OpportunityScoreHistory).count() == 2
        old = session.get(Opportunity, first_opportunity_id)
        assert old is not None and old.opportunity_score == first_row["opportunity_score"]

    # Re-running the later cutoff is idempotent and does not append history.
    repeated = engine.calculate(as_of=t2, config=config)
    assert repeated.reused_existing is True
    assert repeated.run_id == second.run_id
    with repository.db.session() as session:
        assert session.query(OpportunityScoreHistory).count() == 2


def test_future_as_of_is_rejected(repository, clock):
    clock.set(AS_OF)
    with pytest.raises(ValueError, match="as_of must not be in the future"):
        OpportunityEngine(repository).calculate(as_of=AS_OF + timedelta(hours=1))


def test_retroactive_channel_published_at_change_does_not_alter_historical_score(
    repository, clock
):
    t1 = AS_OF
    capture1 = t1 - timedelta(hours=1)
    t2 = t1 + timedelta(hours=2)
    seed_rich_ai_dataset(repository, clock, t1, capture1, prefix="r")
    with repository.db.session() as session:
        old_c2_meta = session.scalars(
            select(ChannelMetadataSnapshot)
            .where(ChannelMetadataSnapshot.channel_id == "c2")
            .order_by(ChannelMetadataSnapshot.id.desc())
        ).first()
        assert old_c2_meta is not None
        old_c2_meta_id = int(old_c2_meta.id)

    clock.set(t1)
    engine = OpportunityEngine(repository)
    config = OpportunityConfig()
    first = engine.calculate(as_of=t1, config=config)
    first_row = first.rows[0]
    old_meta_ids = set(first.channel_metadata_snapshot_ids)
    assert old_meta_ids
    first_counts = first_row["raw_metrics"]["newcomer_analysis"]["category_counts"]
    assert first_counts == {
        "verified_new": 2,
        "small_channel": 1,
        "recently_observed": 0,
        "unknown": 0,
    }

    # Retroactive metadata edits after t1:
    # - c1 gets a new recorded metadata version at t2 (old creation date, renamed)
    # - c2's channel row is edited directly after t1 without a metadata snapshot
    clock.set(t2)
    run_id = repository.start_run("channel_refresh")
    repository.upsert_channel(
        ChannelData(
            "c1",
            title="Renamed Channel c1",
            published_at=t1 - timedelta(days=1000),
            country="US",
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    with repository.db.session() as session:
        new_meta = session.scalars(
            select(ChannelMetadataSnapshot)
            .where(ChannelMetadataSnapshot.channel_id == "c1")
            .order_by(ChannelMetadataSnapshot.id.desc())
        ).first()
        assert new_meta is not None
        new_meta_id = int(new_meta.id)
        assert new_meta_id not in old_meta_ids
        assert new_meta.title == "Renamed Channel c1"
        assert new_meta.published_at == t1 - timedelta(days=1000)
        c2 = session.get(Channel, "c2")
        assert c2 is not None
        c2.title = "Mutated c2 without snapshot"
        c2.published_at = t1 - timedelta(days=1500)

    clock.set(t2 + timedelta(minutes=5))

    # Historical t1 recalculation reuses the exact old run and score: future
    # metadata versions and current channel-row edits are outside its fingerprint.
    historical = engine.calculate(as_of=t1, config=config)
    assert historical.reused_existing is True
    assert historical.run_id == first.run_id
    assert historical.run_key == first.run_key
    assert historical.rows[0]["opportunity_score"] == first_row["opportunity_score"]
    assert historical.rows[0]["potential_score"] == first_row["potential_score"]
    assert historical.rows[0]["evidence_confidence"] == first_row["evidence_confidence"]
    assert set(historical.channel_metadata_snapshot_ids) == old_meta_ids
    assert new_meta_id not in historical.channel_metadata_snapshot_ids
    historical_counts = historical.rows[0]["raw_metrics"]["newcomer_analysis"]["category_counts"]
    assert historical_counts == first_counts
    historical_classifications = historical.rows[0]["raw_metrics"]["newcomer_analysis"]["classifications"]
    assert historical_classifications["c1"]["category"] == "verified_new"
    assert historical_classifications["c2"]["category"] == "verified_new"
    assert historical_classifications["c1"]["channel_metadata_snapshot_id"] in old_meta_ids

    # A new t2 calculation sees the recorded new version for c1 (now small, not
    # verified_new) while c2 still resolves from its snapshot at t1, not the row edit.
    current = engine.calculate(as_of=t2, config=config)
    assert current.reused_existing is False
    assert current.run_id != first.run_id
    assert new_meta_id in current.channel_metadata_snapshot_ids
    current_row = current.rows[0]
    current_counts = current_row["raw_metrics"]["newcomer_analysis"]["category_counts"]
    assert current_counts == {
        "verified_new": 1,
        "small_channel": 2,
        "recently_observed": 0,
        "unknown": 0,
    }
    current_classifications = current_row["raw_metrics"]["newcomer_analysis"]["classifications"]
    assert current_classifications["c1"]["category"] == "small_channel"
    assert current_classifications["c1"]["channel_metadata_snapshot_id"] == new_meta_id
    assert current_classifications["c2"]["category"] == "verified_new"
    assert current_classifications["c2"]["channel_metadata_snapshot_id"] == old_c2_meta_id
    competition_channels = {
        row["channel_id"]: row
        for row in current_row["raw_metrics"]["competition_analysis"]["channels"]
    }
    assert competition_channels["c1"]["channel_metadata_snapshot_id"] == new_meta_id
    assert competition_channels["c2"]["channel_metadata_snapshot_id"] == old_c2_meta_id

    # Old opportunity and history remain immutable.
    with repository.db.session() as session:
        assert session.query(OpportunityRun).count() == 2
        old = session.get(Opportunity, int(first_row["opportunity_id"]))
        assert old is not None
        assert old.opportunity_score == first_row["opportunity_score"]
        assert old.explanation == first_row["explanation"]
        old_history = session.scalars(
            select(OpportunityScoreHistory).where(
                OpportunityScoreHistory.opportunity_id == int(first_row["opportunity_id"])
            )
        ).one()
        assert old_history.opportunity_score == first_row["opportunity_score"]
        assert old_history.as_of == t1


def test_legacy_channel_without_metadata_history_explicit_vs_ordinary_fallback(
    repository, clock
):
    t1 = AS_OF
    capture1 = t1 - timedelta(hours=1)
    # Three similar videos create an emerging trend; then remove all channel
    # metadata snapshots to emulate channels that existed before migration 0008.
    seed_ai_group(repository, clock, t1, capture_at=capture1)
    with repository.db.session() as session:
        session.execute(delete(ChannelMetadataSnapshot))
        c1 = session.get(Channel, "c1")
        assert c1 is not None
        c1.published_at = t1 - timedelta(days=20)
        c1.title = "Legacy recently created channel"
    with repository.db.session() as session:
        assert session.query(ChannelMetadataSnapshot).count() == 0

    clock.set(t1)
    engine = OpportunityEngine(repository)
    config = OpportunityConfig()

    # Explicit historical as_of: no metadata snapshot exists at t1, current row
    # values are NOT substituted, no fake backdated history is fabricated.
    explicit = engine.calculate(as_of=t1, config=config)
    explicit_row = explicit.rows[0]
    assert explicit.reused_existing is False
    assert explicit.channel_metadata_snapshot_ids == []
    explicit_classifications = explicit_row["raw_metrics"]["newcomer_analysis"]["classifications"]
    assert explicit_classifications["c1"]["channel_creation_date_known"] is False
    assert explicit_classifications["c1"]["category"] != "verified_new"
    assert explicit_row["raw_metrics"]["newcomer_analysis"]["category_counts"]["verified_new"] == 0
    with repository.db.session() as session:
        assert session.query(ChannelMetadataSnapshot).count() == 0

    # Ordinary calculation (as_of omitted) on legacy channels with no history at
    # all keeps compatibility and uses the current channel metadata row.
    ordinary = engine.calculate(config=config)
    assert ordinary.reused_existing is False
    assert ordinary.run_id != explicit.run_id
    assert ordinary.as_of == t1
    ordinary_row = ordinary.rows[0]
    assert ordinary.channel_metadata_snapshot_ids == []
    ordinary_classifications = ordinary_row["raw_metrics"]["newcomer_analysis"]["classifications"]
    assert ordinary_classifications["c1"]["channel_creation_date_known"] is True
    assert ordinary_classifications["c1"]["category"] == "verified_new"
    assert ordinary_row["raw_metrics"]["newcomer_analysis"]["category_counts"]["verified_new"] == 1
    with repository.db.session() as session:
        assert session.query(ChannelMetadataSnapshot).count() == 0
        assert session.query(OpportunityRun).count() == 2
