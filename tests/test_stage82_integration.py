from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from discovery.collector import Collector
from discovery.database import (
    Database,
    MonitorAlert,
    MonitorCycle,
    MonitorState,
    Repository,
    TelegramProcessedUpdate,
    ThumbnailAsset,
    VideoThumbnailObservation,
    VideoFeatureRecord,
    VideoMetadataSnapshot,
    VideoData,
    VideoStats,
)
from discovery.patterns.budget import BudgetGuard
from discovery.patterns.extractors import (
    FEATURE_IMAGE_COLOR_STATS,
    FEATURE_IMAGE_PERCEPTUAL_HASH,
    FEATURE_METADATA_TEXT_STATS,
    FeatureExtractionService,
)
from discovery.patterns.features import FeatureStore
from discovery.patterns.handlers import (
    JOB_EXTRACT_METADATA_FEATURES,
    JOB_EXTRACT_THUMBNAIL_FEATURES,
    JOB_THUMBNAIL_FETCH,
    build_default_handlers,
)
from discovery.patterns.jobs import AnalysisJobStore
from discovery.patterns.pipeline import Stage8Scheduler
from discovery.patterns.worker import Stage8Worker
from discovery.vision.thumbnails import ThumbnailFetcher, ThumbnailStore
from tests.stage81_helpers import (
    FakeResponse,
    FakeSession,
    UTC_VIDEO_ID,
    collector_video_payload,
    db_counts,
    fake_collector,
    make_jpeg,
    sample_thumbnails,
    seed_collector_query,
    seed_video,
    stage8_config,
)
from tests.test_collector import make_settings

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _build_worker(
    database,
    config,
    clock,
    job_store,
    session: FakeSession,
    *,
    worker_id: str = "integration-worker",
    concurrency: int = 1,
    service_factory=None,
) -> Stage8Worker:
    def store_factory():
        return ThumbnailStore(
            database,
            config,
            fetcher=ThumbnailFetcher(config, session=session),
            clock=clock,
        )

    handlers = build_default_handlers(
        database,
        config,
        job_store=job_store,
        clock=clock,
        thumbnail_store_factory=store_factory,
        extraction_service_factory=service_factory,
    )
    return Stage8Worker(
        database,
        config,
        job_store=job_store,
        handlers=handlers,
        clock=clock,
        worker_id=worker_id,
        concurrency=concurrency,
        heartbeat_interval=5.0,
        poll_interval=0.02,
    )


def test_collector_to_worker_pipeline_end_to_end_historical_and_no_telegram(
    monkeypatch, database, repository, clock, tmp_path
):
    # Keep the WIP auto-enqueue behavior deterministic regardless of local .env.
    monkeypatch.setenv("S8_AUTO_ENQUEUE_ENABLED", "true")
    monkeypatch.setenv("S8_THUMBNAIL_STORAGE_DIR", str(tmp_path / "thumbs"))
    clock.set(T0)
    seed_collector_query(repository)
    video_id = UTC_VIDEO_ID
    payload = collector_video_payload(
        video_id,
        "channel00001",
        title="Pipeline title",
        description="Pipeline description text",
        topic_categories=("https://en.wikipedia.org/wiki/Technology",),
        thumbnails=sample_thumbnails(video_id),
    )
    fake = fake_collector(payload)
    collected = Collector(fake, repository, make_settings()).discover()
    assert collected["status"] == "completed"
    api_calls_after_collector = list(fake.api_calls)
    assert api_calls_after_collector == [
        "search.list",
        "videos.list",
        "channels.list",
    ]

    with database.session() as session:
        url_observations = (
            session.query(VideoThumbnailObservation)
            .filter(VideoThumbnailObservation.status == "url_observed")
            .all()
        )
        assert len(url_observations) == 3
        snapshot = session.query(VideoMetadataSnapshot).one()
        assert snapshot.description == "Pipeline description text"
        assert snapshot.captured_at == T0

    config = stage8_config(tmp_path)
    job_store = AnalysisJobStore(database, clock=clock)
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    auto_jobs = job_store.list_jobs()
    assert len(auto_jobs) == 2
    assert {job["job_type"] for job in auto_jobs} == {
        JOB_THUMBNAIL_FETCH,
        JOB_EXTRACT_METADATA_FEATURES,
    }
    assert all(job["status"] == "pending" for job in auto_jobs)
    assert {job["payload"]["video_id"] for job in auto_jobs} == {video_id}
    assert job_store.status_counts()["pending"] == 2

    # Repeated enqueue resolves against the Collector auto-enqueued jobs.
    idempotent_enqueue = scheduler.enqueue_for_video(
        video_id, variants=("maxres",)
    )
    assert idempotent_enqueue["thumbnail_jobs"][0]["created"] is False
    assert idempotent_enqueue["metadata_job"]["created"] is False
    duplicate_enqueue = scheduler.enqueue_for_video(video_id, variants=("maxres",))
    assert duplicate_enqueue["thumbnail_jobs"][0]["created"] is False
    assert duplicate_enqueue["metadata_job"]["created"] is False
    assert job_store.status_counts()["pending"] == 2

    clock.advance(minutes=5)
    image_url = f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
    body = make_jpeg(320, 180)
    fake_session = FakeSession(
        {image_url: FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'})}
    )
    worker = _build_worker(database, config, clock, job_store, fake_session)
    stats = worker.run(max_jobs=3)
    assert stats == {
        "processed": 3,
        "completed": 3,
        "failed": 0,
        "pending": 0,
        "lease_lost": 0,
        "budget_denied": 0,
        "stopped": False,
    }
    assert job_store.status_counts()["completed"] == 3
    # Worker made no YouTube API calls.
    assert fake.api_calls == api_calls_after_collector
    assert db_counts(database, ThumbnailAsset) == 1
    assert db_counts(database, VideoThumbnailObservation) == 4
    features = FeatureStore(database, clock=clock).list_features(video_id=video_id)
    assert {item["feature_type"] for item in features} == {
        FEATURE_IMAGE_PERCEPTUAL_HASH,
        FEATURE_IMAGE_COLOR_STATS,
        FEATURE_METADATA_TEXT_STATS,
    }
    assert len(features) == 3
    for feature in features:
        assert feature["provenance"]["feature_class"] == "factual"
        assert feature["provenance"]["interpretation"] is None
        assert feature["extracted_at"] == clock.current
        assert feature["strict_as_of_eligible"] is True
        assert feature["input_as_of"] <= feature["extracted_at"]
    metadata_feature = next(
        item
        for item in features
        if item["feature_type"] == FEATURE_METADATA_TEXT_STATS
    )
    assert metadata_feature["source_kind"] == "metadata_snapshot"
    assert metadata_feature["source_ref"] == str(snapshot.id)
    assert metadata_feature["input_as_of"] == T0
    assert metadata_feature["result"]["description_char_count"] == len(
        "Pipeline description text"
    )
    thumbnail_features = [
        item for item in features if item["source_kind"] == "thumbnail_asset"
    ]
    assert len(thumbnail_features) == 2
    assert {item["source_ref"] for item in thumbnail_features} == {
        thumbnail_features[0]["source_hash"]
    }
    # The actual content observation happened when the worker fetched it.
    assert {item["input_as_of"] for item in thumbnail_features} == {clock.current}

    # Historical visibility: feature extracted at T0+5m must not leak earlier.
    feature_store = FeatureStore(database, clock=clock)
    assert feature_store.list_features(video_id=video_id, as_of=T0 + timedelta(minutes=1)) == []
    assert (
        feature_store.get_latest_feature(
            video_id, FEATURE_METADATA_TEXT_STATS, as_of=T0 + timedelta(minutes=1)
        )
        is None
    )
    assert (
        len(feature_store.list_features(video_id=video_id, as_of=clock.current)) == 3
    )

    # Stored thumbnail file is present and verified; no Telegram/monitor side effects.
    thumbnail_store = ThumbnailStore(database, config, clock=clock)
    asset = thumbnail_store.list_assets()[0]
    assert thumbnail_store.file_store.verify(
        str(asset["relative_path"]), str(asset["sha256"])
    )
    with database.session() as session:
        assert session.query(MonitorState).count() == 0
        assert session.query(MonitorCycle).count() == 0
        assert session.query(MonitorAlert).count() == 0
        assert session.query(TelegramProcessedUpdate).count() == 0

    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["consumed"] == {
        "tasks": 3,
        "image_fetches": 1,
        "image_decodes": 1,
        "vision_calls": 0,
        "paid_cost_micros": 0,
    }
    assert status["active_reserved"]["tasks"] == 0
    assert status["available"]["vision_calls"] == 0
    assert status["available"]["paid_cost_micros"] == 0
    event_types = [event["event_type"] for event in budget.list_events()]
    assert event_types.count("reserved") == 3
    assert event_types.count("committed") == 3
    assert "denied" not in event_types


def test_collector_auto_enqueues_stage8_jobs_idempotently(
    monkeypatch, database, repository, clock, tmp_path
):
    monkeypatch.setenv("S8_AUTO_ENQUEUE_ENABLED", "true")
    monkeypatch.setenv("S8_THUMBNAIL_STORAGE_DIR", str(tmp_path / "thumbs"))
    clock.set(T0)
    seed_collector_query(repository)
    video_id = UTC_VIDEO_ID
    payload = collector_video_payload(
        video_id,
        "channel00001",
        title="Auto enqueue title",
        description="Auto enqueue description",
        topic_categories=("https://en.wikipedia.org/wiki/Technology",),
        thumbnails=sample_thumbnails(video_id),
    )
    collected = Collector(
        fake_collector(payload), repository, make_settings()
    ).discover()
    assert collected["status"] == "completed"
    assert collected["errors"] == []

    job_store = AnalysisJobStore(database, clock=clock)
    jobs = job_store.list_jobs()
    assert len(jobs) == 2
    assert {job["job_type"] for job in jobs} == {
        JOB_THUMBNAIL_FETCH,
        JOB_EXTRACT_METADATA_FEATURES,
    }
    assert all(job["status"] == "pending" for job in jobs)
    assert {job["payload"]["video_id"] for job in jobs} == {video_id}
    assert job_store.status_counts()["pending"] == 2

    # Auto-enqueue is bookkeeping only: no worker ran and no budget was spent.
    config = stage8_config(tmp_path)
    budget = BudgetGuard(database, config, clock=clock)
    assert budget.list_reservations() == []
    assert budget.list_events() == []

    # Explicit enqueue is idempotent against the auto-created jobs.
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    repeated = scheduler.enqueue_for_video(video_id, variants=("maxres",))
    assert repeated["thumbnail_jobs"][0]["created"] is False
    assert repeated["metadata_job"]["created"] is False
    after = job_store.list_jobs()
    assert [job["id"] for job in after] == [job["id"] for job in jobs]
    assert job_store.status_counts()["pending"] == 2


def test_missing_url_image_and_missing_source_are_handled_without_fake_features(
    database, repository, clock, tmp_path
):
    clock.set(T0)
    video_id = UTC_VIDEO_ID
    seed_video(
        repository,
        video_id=video_id,
        thumbnail_urls=sample_thumbnails(video_id),
    )
    config = stage8_config(tmp_path, job_max_attempts=1)
    job_store = AnalysisJobStore(database, clock=clock, max_attempts=1)
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    job = scheduler.enqueue_thumbnail_fetch(
        video_id, variant="maxres", priority=1
    )["job"]
    fake_session = FakeSession(
        {f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg": FakeResponse(404, b"", {})}
    )
    worker = _build_worker(
        database, config, clock, job_store, fake_session, worker_id="missing-worker"
    )
    result = worker.run_once()
    assert result.job_id == job["id"]
    assert result.status == "failed"
    assert result.retryable is True
    assert "missing" in (result.error or "")
    assert db_counts(database, ThumbnailAsset) == 0
    assert db_counts(database, VideoThumbnailObservation) == 4  # 3 URL + 1 missing
    assert FeatureStore(database, clock=clock).count_features() == 0
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 0
    assert status["consumed"]["image_fetches"] == 0
    assert status["reservation_counts"]["released"] == 1

    # Feature extraction for a video with no available thumbnail observation
    # completes as an explicit skipped outcome, not fabricated features.
    job_store.enqueue(
        job_type=JOB_EXTRACT_THUMBNAIL_FEATURES,
        dedupe_key="feature-without-thumbnail",
        payload={"video_id": video_id},
    )
    skipped = worker.run_once()
    assert skipped.status == "completed"
    assert skipped.outcome["status"] == "skipped_missing_source"
    assert skipped.outcome["feature_ids"] == []
    assert FeatureStore(database, clock=clock).count_features() == 0
    assert budget.status(now=clock.current)["consumed"]["tasks"] == 1


def test_corrupt_asset_fails_job_is_quarantined_refetched_and_features_recovered(
    database, repository, clock, tmp_path
):
    clock.set(T0)
    video_id = UTC_VIDEO_ID
    seed_video(
        repository,
        video_id=video_id,
        description="corrupt asset test",
        topic_categories=("topic",),
        thumbnail_urls=sample_thumbnails(video_id),
    )
    config = stage8_config(tmp_path, job_max_attempts=1)
    job_store = AnalysisJobStore(database, clock=clock, max_attempts=1)
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    image_url = f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
    body = make_jpeg(320, 180)
    fake_session = FakeSession(
        {
            image_url: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'}),
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'}),
            ]
        }
    )
    scheduler.enqueue_thumbnail_fetch(video_id, variant="maxres", priority=5)
    worker = _build_worker(
        database, config, clock, job_store, fake_session, worker_id="corrupt-worker"
    )
    assert worker.run(max_jobs=1)["completed"] == 1
    thumbnail_store = ThumbnailStore(database, config, clock=clock)
    asset = thumbnail_store.list_assets()[0]
    asset_path = tmp_path / "thumbs" / str(asset["relative_path"])
    assert asset_path.is_file()
    asset_path.write_bytes(b"corrupted on disk")
    clock.advance(minutes=1)
    failed = worker.run_once()
    assert failed.job_id is not None
    assert failed.status == "failed"
    assert "SHA-256" in (failed.error or "") or "corrupt" in (failed.error or "").lower()
    assert FeatureStore(database, clock=clock).count_features(video_id=video_id) == 0
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["active_reserved"]["tasks"] == 0
    assert status["consumed"]["image_decodes"] == 0

    dry = thumbnail_store.reconcile(dry_run=True, min_age_seconds=0, now=clock.current)
    assert asset["sha256"] in dry["corrupt_asset_files"]
    applied = thumbnail_store.reconcile(
        dry_run=False, min_age_seconds=0, now=clock.current
    )
    assert len(applied["quarantined_files"]) == 1
    assert not asset_path.exists()
    manifests = list((tmp_path / "thumbs" / ".quarantine").rglob("reason.json"))
    assert len(manifests) == 1

    # A fresh thumbnail_fetch job key refetches the same URL; since the prior
    # asset is unusable, the store performs an unconditional GET and restores it.
    refetch = scheduler.enqueue_thumbnail_fetch(
        video_id,
        variant="maxres",
        source_url=image_url,
        url_observation_id=9999,
        priority=5,
    )
    assert refetch["created"] is True
    clock.advance(minutes=1)
    restored_stats = worker.run(max_jobs=2)
    assert restored_stats["completed"] == 2
    assert asset_path.read_bytes() == body
    assert thumbnail_store.file_store.verify(
        str(asset["relative_path"]), str(asset["sha256"])
    )
    features = FeatureStore(database, clock=clock).list_features(video_id=video_id)
    assert {item["feature_type"] for item in features} == {
        FEATURE_IMAGE_PERCEPTUAL_HASH,
        FEATURE_IMAGE_COLOR_STATS,
    }
    assert all(
        item["provenance"]["feature_class"] == "factual" for item in features
    )
    status = budget.status(now=clock.current)
    assert status["active_reserved"]["tasks"] == 0
    assert status["consumed"]["image_decodes"] == 1


def test_budget_exhaustion_blocks_later_jobs_and_is_journaled(database, repository, clock, tmp_path):
    clock.set(T0)
    first_video = "vid00000051"
    second_video = "vid00000052"
    seed_video(repository, video_id=first_video, channel_id="channel00051", description="one")
    seed_video(repository, video_id=second_video, channel_id="channel00052", description="two")
    config = stage8_config(
        tmp_path,
        job_max_attempts=1,
        budget_max_tasks_per_day=1,
        budget_reservation_ttl_seconds=60,
    )
    job_store = AnalysisJobStore(database, clock=clock, max_attempts=1)
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    first_job = scheduler.enqueue_metadata_feature_extraction(
        first_video, priority=10
    )["job"]
    second_job = scheduler.enqueue_metadata_feature_extraction(
        second_video, priority=1
    )["job"]
    worker = _build_worker(
        database,
        config,
        clock,
        job_store,
        FakeSession(),
        worker_id="budget-worker",
    )
    stats = worker.run(max_jobs=2)
    assert stats["processed"] == 2
    assert stats["completed"] == 1
    assert stats["failed"] == 1
    assert stats["budget_denied"] == 1
    assert job_store.get_job(int(first_job["id"]))["status"] == "completed"
    failed_row = job_store.get_job(int(second_job["id"]))
    assert failed_row["status"] == "failed"
    assert "budget denied" in failed_row["last_error"]
    features = FeatureStore(database, clock=clock).list_features()
    assert len(features) == 1
    assert features[0]["video_id"] == first_video
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 1
    assert status["available"]["tasks"] == 0
    assert status["active_reserved"]["tasks"] == 0
    assert len(budget.list_events(event_type="denied")) == 1
    assert len(budget.list_events(event_type="committed")) == 1


def test_worker_restart_persists_assets_features_jobs_and_budget(
    database, repository, clock, tmp_path
):
    clock.set(T0)
    video_one = "vid00000061"
    video_two = "vid00000062"
    seed_video(repository, video_id=video_one, channel_id="channel00061", description="one")
    config = stage8_config(tmp_path)
    job_store = AnalysisJobStore(database, clock=clock)
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    scheduler.enqueue_metadata_feature_extraction(video_one)
    worker = _build_worker(
        database, config, clock, job_store, FakeSession(), worker_id="restart-1"
    )
    assert worker.run(max_jobs=1)["completed"] == 1

    # Simulate an application restart with brand-new database/stores/worker.
    restarted_db = Database(database.url)
    try:
        restarted_store = AnalysisJobStore(restarted_db, clock=clock)
        restarted_budget = BudgetGuard(restarted_db, config, clock=clock)
        restarted_features = FeatureStore(restarted_db, clock=clock)
        assert restarted_store.status_counts()["completed"] == 1
        assert len(restarted_features.list_features(video_id=video_one)) == 1
        assert restarted_budget.status(now=clock.current)["consumed"]["tasks"] == 1
        # Completed dedupe keys are not re-created or re-processed.
        restarted_scheduler = Stage8Scheduler(
            restarted_db, config, job_store=restarted_store, clock=clock
        )
        assert (
            restarted_scheduler.enqueue_metadata_feature_extraction(video_one)[
                "created"
            ]
            is False
        )
        # A new job for another video is processed after restart with cumulative budget.
        seed_video(
            repository,
            video_id=video_two,
            channel_id="channel00062",
            description="two",
        )
        restarted_scheduler.enqueue_metadata_feature_extraction(video_two)
        handlers = build_default_handlers(
            restarted_db,
            config,
            job_store=restarted_store,
            clock=clock,
            thumbnail_store_factory=lambda: ThumbnailStore(
                restarted_db, config, clock=clock
            ),
        )
        restarted_worker = Stage8Worker(
            restarted_db,
            config,
            job_store=restarted_store,
            handlers=handlers,
            clock=clock,
            worker_id="restart-2",
            heartbeat_interval=5.0,
        )
        result = restarted_worker.run_once()
        assert result.status == "completed"
        assert len(restarted_features.list_features(video_id=video_two)) == 1
        status = restarted_budget.status(now=clock.current)
        assert status["consumed"]["tasks"] == 2
    finally:
        restarted_db.dispose()


def test_reprocessing_after_feature_version_bump_through_worker_appends_new_features(
    database, repository, clock, tmp_path
):
    import dataclasses

    from discovery.patterns.extractors import ExtractionVersions

    clock.set(T0)
    video_id = "vid00000063"
    seed_video(
        repository, video_id=video_id, channel_id="channel00063", description="text"
    )
    config = stage8_config(tmp_path)
    job_store = AnalysisJobStore(database, clock=clock)
    base_versions = ExtractionVersions()
    scheduler_v1 = Stage8Scheduler(
        database,
        config,
        job_store=job_store,
        versions=base_versions,
        clock=clock,
    )
    first_job = scheduler_v1.enqueue_metadata_feature_extraction(video_id)["job"]
    worker_v1 = _build_worker(
        database, config, clock, job_store, FakeSession(), worker_id="v1-worker"
    )
    assert worker_v1.run_once().job_id == first_job["id"]
    assert len(FeatureStore(database, clock=clock).list_features(video_id=video_id)) == 1

    bumped = dataclasses.replace(
        base_versions,
        metadata_text_feature_version="text-stats-v2",
        metadata_text_algorithm_version="unicode-text-stats-2.0",
    )
    scheduler_v2 = Stage8Scheduler(
        database, config, job_store=job_store, versions=bumped, clock=clock
    )
    second_enqueue = scheduler_v2.enqueue_metadata_feature_extraction(video_id)
    assert second_enqueue["created"] is True
    assert second_enqueue["job"]["id"] != first_job["id"]

    def service_factory():
        return FeatureExtractionService(
            database, config, clock=clock, versions=bumped
        )

    worker_v2 = _build_worker(
        database,
        config,
        clock,
        job_store,
        FakeSession(),
        worker_id="v2-worker",
        service_factory=service_factory,
    )
    result = worker_v2.run_once()
    assert result.status == "completed"
    assert result.outcome["feature_types"] == [FEATURE_METADATA_TEXT_STATS]
    features = FeatureStore(database, clock=clock).list_features(video_id=video_id)
    assert len(features) == 2
    assert {item["feature_version"] for item in features} == {
        "text-stats-v1",
        "text-stats-v2",
    }
    assert {item["algorithm_version"] for item in features} == {
        "unicode-text-stats-1.0",
        "unicode-text-stats-2.0",
    }
    assert features[0]["id"] != features[1]["id"]
    status = BudgetGuard(database, config, clock=clock).status(now=clock.current)
    assert status["consumed"]["tasks"] == 2
    assert status["active_reserved"]["tasks"] == 0


def test_concurrent_worker_processes_multiple_videos_without_duplicates(
    database, repository, clock, tmp_path
):
    clock.set(T0)
    video_ids = ["vid00000071", "vid00000072", "vid00000073", "vid00000074"]
    for index, video_id in enumerate(video_ids):
        seed_video(
            repository,
            video_id=video_id,
            channel_id=f"channel0007{index}",
            description=f"description {index}",
        )
    config = stage8_config(tmp_path, job_max_attempts=2)
    job_store = AnalysisJobStore(database, clock=clock)
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    for video_id in video_ids:
        scheduler.enqueue_metadata_feature_extraction(
            video_id, priority=len(video_id)
        )
    worker = _build_worker(
        database,
        config,
        clock,
        job_store,
        FakeSession(),
        worker_id="concurrent-integration",
        concurrency=2,
    )
    stats = worker.run(max_jobs=4)
    assert stats["processed"] == 4
    assert stats["completed"] == 4
    assert stats["failed"] == 0
    assert job_store.status_counts()["completed"] == 4
    features = FeatureStore(database, clock=clock).list_features()
    assert len(features) == 4
    assert sorted(item["video_id"] for item in features) == sorted(video_ids)
    budget = BudgetGuard(database, config, clock=clock)
    status = budget.status(now=clock.current)
    assert status["consumed"]["tasks"] == 4
    assert status["active_reserved"]["tasks"] == 0
