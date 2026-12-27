from __future__ import annotations

import os
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select, text

from discovery.ai import (
    AIConfig,
    AIRequest,
    BudgetGuard,
    BudgetLimitExceeded,
    EvidenceBuilder,
    MetadataIntelligence,
    analyze_metadata,
    create_database_backup,
    verify_stage6_backup,
)
from discovery.ai.budget import BudgetConfigurationError
from discovery.collector import Collector, SearchPage
from discovery.config import Settings
from discovery.database import (
    Channel,
    Database,
    Repository,
    Video,
    VideoMetadataSnapshot,
    VideoSnapshot,
)
from discovery.database.migrations import get_schema_version, upgrade_database
from discovery.opportunities.components import compute_data_confidence
from discovery.opportunities.config import OpportunityConfig
from discovery.analytics.report import build_report
from tests.conftest import MutableClock, sqlite_url
from tests.fakes import FakeClient
from main import main
from tests.test_ai_evidence_metadata import make_manual_bundle, sample
from tests.test_final_audit_integration import T0, T2

UTC = timezone.utc


def test_metadata_intelligence_does_not_confirm_patterns_from_insufficient_history():
    # One-snapshot videos have data_confidence capped low and insufficient_data=True.
    samples = []
    for index in range(6):
        item = sample(
            f"v{index}",
            f"c{index % 3}",
            title=f"AI tools lesson {index}",
            format="shorts",
            duration=45,
            success_flags={
                "outlier": None,
                "rapid_growth": None,
                "data_confidence": 0.25,
                "views_per_day": 1000.0 + index * 500.0,
            },
        )
        item["insufficient_data"] = True
        samples.append(item)
    result = analyze_metadata(make_manual_bundle(samples))
    assert result.success["basis"] == "insufficient_success_signal"
    assert result.success["successful_videos"] == 0
    assert result.success["unknown_success_videos"] == 6
    assert all(
        pattern.status == "insufficient_data" and pattern.pattern_support is None
        for pattern in result.patterns
    )


def test_evidence_builder_does_not_leak_member_metadata_pointing_to_future_snapshot(
    database, clock
):
    from discovery.database import Trend, TrendGroupVideo, TrendRun, VideoData, VideoStats

    clock.set(T2)
    repo = Repository(database, clock=clock)
    run_id = repo.start_run("seed")
    repo.upsert_video(
        VideoData(
            "v1",
            channel_id="c1",
            title="Old safe title",
            published_at=T2 - timedelta(days=1),
            stats=VideoStats(100, 1, 1),
        ),
        run_id=run_id,
    )
    repo.finish_run(run_id)
    with database.session() as session:
        past_metadata = session.scalars(
            select(VideoMetadataSnapshot)
            .where(VideoMetadataSnapshot.video_id == "v1")
            .order_by(VideoMetadataSnapshot.id.desc())
        ).first()
        assert past_metadata is not None
        future_metadata = VideoMetadataSnapshot(
            video_id="v1",
            captured_at=T2 + timedelta(hours=2),
            format="shorts",
            format_is_estimate=False,
            title="FUTURE TITLE",
            channel_id="c1",
        )
        session.add(future_metadata)
        session.flush()
        trend_run = TrendRun(
            run_key="future-meta-run",
            calculated_at=T2,
            as_of=T2,
            algorithm_version="stage4-trends-v1",
            input_fingerprint="i" * 64,
            status="completed",
        )
        session.add(trend_run)
        session.flush()
        trend = Trend(
            trend_run_id=int(trend_run.id),
            trend_key="future-meta-trend",
            label="future-meta",
            status="emerging",
            trend_score=50.0,
            created_at=T2,
        )
        session.add(trend)
        session.flush()
        session.add(
            TrendGroupVideo(
                trend_id=int(trend.id),
                video_id="v1",
                channel_id="c1",
                title="FUTURE MEMBER TITLE",
                published_at=T2 - timedelta(days=1),
                format="shorts",
                metadata_snapshot_id=int(future_metadata.id),
                latest_views=1,
            )
        )
        # Another member for which there is NO metadata row <= as_of at all, and
        # whose member metadata_snapshot_id points to an unavailable/future row.
        session.add(
            Video(
                video_id="v2",
                channel_id="c1",
                title="Current v2 title must not leak",
                published_at=T2 - timedelta(days=1),
                format="long_form",
                created_at=T2,
                updated_at=T2,
            )
        )
        session.flush()
        future_metadata_v2 = VideoMetadataSnapshot(
            video_id="v2",
            captured_at=T2 + timedelta(hours=3),
            format="shorts",
            format_is_estimate=False,
            title="FUTURE V2 TITLE",
            channel_id="c1",
        )
        session.add(future_metadata_v2)
        session.flush()
        session.add(
            TrendGroupVideo(
                trend_id=int(trend.id),
                video_id="v2",
                channel_id="c1",
                title="FUTURE MEMBER V2 TITLE",
                published_at=T2 - timedelta(days=1),
                format="shorts",
                metadata_snapshot_id=int(future_metadata_v2.id),
                latest_views=1,
            )
        )
        session.flush()
        trend_id = int(trend.id)
    bundle = EvidenceBuilder(repo, clock=clock).build_trend(trend_id, as_of=T2)
    v1 = next(item for item in bundle.video_samples if item["video_id"] == "v1")
    assert v1["title"] == "Old safe title"
    assert v1["format"] == "unknown"  # historical snapshot recorded unknown format, not future shorts
    v2 = next(item for item in bundle.video_samples if item["video_id"] == "v2")
    assert v2["title"] is None
    assert v2["format"] == "unknown"
    assert any("treated as unknown" in item for item in bundle.limitations)


def test_historical_report_uses_metadata_snapshots_and_hides_future_title_and_channel(
    repository, clock
):
    from discovery.database import ChannelData, ChannelStats, VideoData, VideoStats

    clock.set(T0)
    run1 = repository.start_run("seed")
    repository.upsert_channel(
        ChannelData("c1", title="Old Channel", stats=ChannelStats(100, 1000, 1)),
        run_id=run1,
    )
    repository.upsert_video(
        VideoData(
            "v1",
            channel_id="c1",
            channel_title="Old Channel",
            title="Old title",
            published_at=T0 - timedelta(days=1),
            duration="PT10M",
            duration_seconds=600,
            format="long_form",
            stats=VideoStats(100, 1, 1),
        ),
        run_id=run1,
    )
    repository.finish_run(run1)

    clock.set(T2)
    run2 = repository.start_run("refresh")
    repository.upsert_channel(
        ChannelData("c1", title="New Channel", stats=ChannelStats(5000, 9000, 2)),
        run_id=run2,
    )
    repository.upsert_video(
        VideoData(
            "v1",
            channel_id="c1",
            channel_title="New Channel",
            title="New future title",
            published_at=T0 - timedelta(days=1),
            duration="PT1M",
            duration_seconds=60,
            format="short_candidate",
            stats=VideoStats(9000, 90, 9),
        ),
        run_id=run2,
    )
    repository.finish_run(run2)

    historical = build_report(repository, limit=10, as_of=T0)
    assert len(historical) == 1
    assert historical[0]["title"] == "Old title"
    assert historical[0]["channel_title"] == "Old Channel"
    assert historical[0]["views"] == 100
    assert historical[0]["subs"] == 100
    assert historical[0]["format"] == "long_form"
    current = build_report(repository, limit=10, as_of=T2)
    assert current[0]["title"] == "New future title"
    assert current[0]["channel_title"] == "New Channel"
    assert current[0]["views"] == 9000
    assert current[0]["subs"] == 5000
    assert current[0]["format"] == "short_candidate"


def test_opportunity_data_confidence_ignores_unrelated_video_snapshots():
    from discovery.opportunities.types import (
        ChannelObservation,
        OpportunityVideo,
        VideoSnapshotObservation,
    )

    as_of = T2
    selected = OpportunityVideo(
        video_id="selected",
        channel_id="c1",
        published_at=as_of - timedelta(days=1),
        format="long_form",
        latest_views=100,
        views_per_day=100.0,
        data_confidence=0.5,
        video_snapshot_ids=(1, 2),
    )
    unrelated_snapshots = {
        "selected": [
            VideoSnapshotObservation(1, as_of - timedelta(hours=2), 50),
            VideoSnapshotObservation(2, as_of - timedelta(hours=1), 100),
        ],
        "unrelated": [
            VideoSnapshotObservation(99, as_of - timedelta(hours=2), 1),
            VideoSnapshotObservation(100, as_of - timedelta(hours=1), 2),
        ],
    }
    result = compute_data_confidence(
        [selected],
        unrelated_snapshots,
        {"c1": ChannelObservation(channel_id="c1")},
        windows={},
        as_of=as_of,
        config=OpportunityConfig(),
    )
    observed_ids = result.details["inputs"]["observed_snapshot_ids"]
    assert observed_ids == [1, 2]
    assert 99 not in observed_ids and 100 not in observed_ids


def test_collector_repeat_collection_with_incomplete_and_missing_api_payload_preserves_data(
    repository, clock
):
    clock.set(T0)
    for query in repository.list_search_queries():
        repository.delete_search_query(int(query["id"]))
    repository.create_search_query("AI tools for teachers")
    full_video = {
        "id": "v1",
        "snippet": {
            "title": "Original complete title",
            "channelId": "c1",
            "channelTitle": "Original Channel",
            "publishedAt": "2026-01-09T12:00:00Z",
            "description": "original description",
            "tags": ["ai", "teachers"],
            "defaultLanguage": "en",
            "categoryId": "27",
        },
        "contentDetails": {"duration": "PT10M", "definition": "hd", "caption": "true"},
        "statistics": {"viewCount": "100", "likeCount": "10", "commentCount": "2"},
    }
    channel = {
        "id": "c1",
        "snippet": {
            "title": "Original Channel",
            "publishedAt": "2025-01-01T00:00:00Z",
            "country": "US",
        },
        "statistics": {
            "subscriberCount": "1000",
            "viewCount": "20000",
            "videoCount": "10",
        },
    }
    fake = FakeClient(
        search_pages={"AI tools for teachers": [SearchPage([{"id": {"videoId": "v1"}}])]},
        videos={"v1": full_video},
        channels={"c1": channel},
    )
    settings = Settings(database_path=Path(repository.db.url.database), youtube_api_key=None)
    collector = Collector(fake, repository, settings, clock=clock)
    first = collector.discover(max_queries=1, max_pages=1, results_per_query=10)
    assert first["status"] == "completed" and first["videos_new"] == 1

    # Incomplete second payload: only statistics present, metadata missing.
    clock.advance(minutes=30)
    partial_video = {
        "id": "v1",
        "snippet": {},
        "contentDetails": {},
        "statistics": {"viewCount": "250", "likeCount": None},
    }
    fake.videos = {"v1": partial_video}
    second = collector.refresh(video_limit=10, channel_limit=10)
    assert second["status"] == "completed"
    with repository.db.session() as session:
        video = session.get(Video, "v1")
        assert video is not None
        assert video.title == "Original complete title"
        assert video.channel_title == "Original Channel"
        assert video.duration == "PT10M"
        assert video.duration_seconds == 600
        assert video.default_language == "en"
        assert video.category_id == "27"
        assert video.tags == ["ai", "teachers"]
        assert video.format == "long_form"
        snapshots = session.scalars(
            select(VideoSnapshot)
            .where(VideoSnapshot.video_id == "v1")
            .order_by(VideoSnapshot.id.asc())
        ).all()
        assert [s.view_count for s in snapshots] == [100, 250]
        assert snapshots[-1].like_count is None

    # Third collection: API returns no items at all (deleted/private/unavailable).
    clock.advance(minutes=30)
    fake.videos = {}
    fake.channels = {}
    third = collector.refresh(video_limit=10, channel_limit=10)
    assert third["status"] == "completed"
    assert third["items_skipped"] >= 2
    with repository.db.session() as session:
        video = session.get(Video, "v1")
        assert video is not None and video.title == "Original complete title"
        channel_row = session.get(Channel, "c1")
        assert channel_row is not None and channel_row.title == "Original Channel"
        assert session.execute(
            text("SELECT COUNT(*) FROM video_snapshots WHERE video_id='v1'")
        ).scalar_one() == 2


def test_backup_can_restore_and_be_used_on_an_isolated_database(tmp_path, repository, clock):
    clock.set(T2)
    run_id = repository.start_run("seed")
    repository.create_search_query("backup restore query")
    repository.finish_run(run_id)
    backup_path = tmp_path / "restore_source.sqlite"
    created = create_database_backup(repository.db, backup_path, clock=clock)
    assert created["integrity_check"] == "ok"
    assert created["schema_version"] == "0013"
    verified = verify_stage6_backup(backup_path)
    assert verified["schema_version"] == "0013"

    # Restore means copying the backup file to a new location and opening it as
    # a normal writable database with intact schema/data.
    restored_path = tmp_path / "restored.sqlite"
    restored_path.write_bytes(backup_path.read_bytes())
    url = sqlite_url(restored_path)
    with Database(url) as restored_db:
        assert get_schema_version(restored_db.engine) == "0013"
        restored_repo = Repository(restored_db, clock=clock)
        assert any(
            query["phrase"] == "backup restore query"
            for query in restored_repo.list_search_queries()
        )
        new_run = restored_repo.start_run("after_restore")
        restored_repo.finish_run(new_run)
        assert restored_repo.get_run(new_run)["status"] == "completed"
        with restored_db.session() as session:
            assert session.execute(text("PRAGMA integrity_check")).scalar_one() == "ok"
            assert session.execute(text("PRAGMA foreign_key_check")).all() == []
    # Original DB untouched by restore test.
    assert repository.get_run(1) is not None


def test_cli_config_provider_are_database_free_and_backup_does_not_auto_migrate(
    tmp_path, monkeypatch, capsys
):
    for key in list(os.environ):
        if key.upper().startswith("AI_"):
            monkeypatch.delenv(key, raising=False)
    missing_db = tmp_path / "does_not_exist.db"
    monkeypatch.setenv("DATABASE_PATH", str(missing_db))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    assert main(["ai", "config"]) == 0
    assert "AI CONFIGURATION" in capsys.readouterr().out
    assert main(["ai", "provider"]) == 0
    assert "AI PROVIDER READINESS" in capsys.readouterr().out
    assert not missing_db.exists()

    # Backup command must capture pre-migration schema and not run upgrade first.
    old_db = tmp_path / "pre_migration_0009.db"
    upgrade_database(sqlite_url(old_db), "0009")
    monkeypatch.setenv("DATABASE_PATH", str(old_db))
    backup_path = tmp_path / "pre_migration_backup.sqlite"
    assert main(
        ["ai", "backup", "--kind", "database", "--output", str(backup_path)]
    ) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "0009"
    assert payload["backup_kind"] == "database_migration"
    with Database(sqlite_url(old_db)) as db:
        assert get_schema_version(db.engine) == "0009"
    assert verify_stage6_backup(backup_path)["schema_version"] == "0009"


def test_budget_guard_multiple_sqlite_connections_cannot_overreserve(tmp_path):
    path = tmp_path / "budget_connections.db"
    url = sqlite_url(path)
    upgrade_database(url)
    with Database(url) as setup_db:
        Repository(setup_db)

    config = AIConfig(
        daily_max_requests=3,
        run_max_requests=3,
        daily_max_input_tokens=100000,
        run_max_input_tokens=100000,
        daily_max_output_tokens=10000,
        run_max_output_tokens=10000,
        max_output_tokens=10,
    )
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    request = AIRequest(task="test", system_prompt="s", input_payload={"x": 1}, max_output_tokens=5)
    successes: list[int] = []
    failures: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(10)

    def worker():
        db = Database(url)
        try:
            repo = Repository(db, clock=lambda: now)
            guard = BudgetGuard(repo, config, clock=lambda: now)
            barrier.wait()
            try:
                reservation = guard.reserve(request, provider="fake", model="m")
                with lock:
                    successes.append(int(reservation.id))
            except BudgetLimitExceeded as exc:
                with lock:
                    failures.append(exc.reason)
        finally:
            db.dispose()

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(successes) == 3
    assert len(failures) == 7
    with Database(url) as db:
        repo = Repository(db, clock=lambda: now)
        calls = repo.list_ai_llm_calls(limit=100)
        assert len(calls) == 3
        assert all(call["status"] == "reserved" for call in calls)
