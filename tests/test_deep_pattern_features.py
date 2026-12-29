from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from io import BytesIO

from PIL import Image
from sqlalchemy import select

from discovery.collector import Collector
from discovery.database import (
    Channel,
    ChannelData,
    ChannelFeatureRecord,
    ChannelImageObservation,
    ChannelSnapshot,
    ChannelVisualMetadata,
    PatternHypothesis,
    PatternRun,
    Video,
    VideoData,
    VideoFeatureRecord,
    VideoMetadataSnapshot,
    VideoSnapshot,
    VideoStats,
)
from discovery.patterns import (
    ChannelImageFetcher,
    ChannelImageStore,
    ChannelVisualFeatureExtractor,
    FEATURE_TRANSCRIPT_NARRATIVE_SIGNALS,
    FeatureExtractionService,
    FeatureStore,
    PatternAnalysisConfig,
    PatternAnalysisEngine,
    Stage8Config,
    Stage8Scheduler,
    TranscriptStore,
    analyze_image,
    content_metadata_signals,
    transcript_signals,
)
from discovery.patterns.dataset import PatternDatasetBuilder
from discovery.patterns.jobs import AnalysisJobStore
from discovery.vision.thumbnails import ThumbnailFetcher
from tests.stage81_helpers import (
    FakeResponse,
    FakeSession,
    collector_video_payload,
    fake_collector,
    make_jpeg,
    seed_collector_query,
    seed_video,
    stage8_config,
)
from tests.test_collector import make_settings

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _image_bytes(color: tuple[int, int, int], size=(320, 180), *, skin=False) -> bytes:
    image = Image.new("RGB", size, color)
    if skin:
        from PIL import ImageDraw

        draw = ImageDraw.Draw(image)
        draw.ellipse((size[0] // 3, size[1] // 5, 2 * size[0] // 3, 4 * size[1] // 5), fill=(210, 160, 130))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def test_visual_descriptors_are_meaningful_not_only_exact_hash():
    bright = Image.open(BytesIO(_image_bytes((220, 80, 40))))
    dark = Image.open(BytesIO(_image_bytes((20, 30, 90))))
    portrait = Image.open(BytesIO(_image_bytes((40, 120, 200), skin=True)))
    a = analyze_image(bright)
    b = analyze_image(dark)
    c = analyze_image(portrait)
    assert a["visual_schema_version"] == "visual-style-v1"
    assert a == analyze_image(bright)
    assert a["dominant_hue_family"] != b["dominant_hue_family"]
    assert a["luma_label"] != b["luma_label"]
    assert a["visual_style_cluster"] != b["visual_style_cluster"]
    assert c["person_region_signal"] is True
    assert c["skin_tone_share"] >= 0.05
    assert c["skin_zone"] in {"left", "center", "right"}
    assert "visual_style_cluster" in c


def test_content_signals_and_transcript_are_used_only_when_present(
    database, repository, clock, tmp_path
):
    clock.set(T0)
    seed_video(
        repository,
        video_id="vid00000091",
        channel_id="ch00000091",
        title="Why do people miss this secret?",
        description="Chapters 00:00 Intro https://example.com #tag",
    )
    service = FeatureExtractionService(database, stage8_config(tmp_path), clock=clock)
    first = service.extract_metadata_features("vid00000091", extracted_at=T0)
    meta_result = first.features[0]["result"]
    assert meta_result["title_question_hook"] is True
    assert meta_result["title_curiosity_gap"] is True
    assert meta_result["description_has_timestamps"] is True
    assert meta_result["description_has_links"] is True
    assert meta_result["description_has_hashtags"] is True
    assert [f["feature_type"] for f in first.features] == ["metadata_text_stats"]
    store = FeatureStore(database, clock=clock)
    assert store.get_latest_feature("vid00000091", FEATURE_TRANSCRIPT_NARRATIVE_SIGNALS) is None

    TranscriptStore(database, clock=clock).save_transcript(
        "vid00000091",
        "Why does this happen? You will discover the hidden conflict. "
        "At the end, the resolution changes everything. Subscribe now.",
        language="en",
        source="manual_test",
        segments=[
            {"start": 0, "end": 10, "text": "Why does this happen?"},
            {"start": 10, "end": 40, "text": "You will discover the hidden conflict."},
        ],
        captured_at=T0,
    )
    second = service.extract_metadata_features(
        "vid00000091", extracted_at=T0 + timedelta(minutes=1)
    )
    types = [f["feature_type"] for f in second.features]
    assert "metadata_text_stats" in types
    assert FEATURE_TRANSCRIPT_NARRATIVE_SIGNALS in types
    transcript_feature = next(
        f for f in second.features if f["feature_type"] == FEATURE_TRANSCRIPT_NARRATIVE_SIGNALS
    )
    assert transcript_feature["source_kind"] == "content_artifact"
    result = transcript_feature["result"]
    assert result["transcript_opens_with_question"] is True
    assert result["transcript_hook_direct_address"] is True
    assert result["transcript_has_conflict_markers"] is True
    assert result["transcript_has_resolution_near_end"] is True
    assert result["transcript_timed"] is True
    assert result["transcript_hook_words"] >= 1
    assert all(v is not None for v in transcript_signals("Some text", None).values() if isinstance(v, bool))


def test_channel_avatar_and_banner_collection_fetch_and_feature_extraction(
    database, repository, clock, tmp_path
):
    clock.set(T0)
    run_id = repository.start_run("channels")
    avatar_url = "https://yt3.googleusercontent.com/avatar-test=s800"
    banner_url = "https://yt3.googleusercontent.com/banner-test=w2120"
    repository.upsert_channel(
        ChannelData(
            channel_id="ch00000101",
            title="Branded channel",
            thumbnail_urls={"high": {"url": avatar_url, "width": 800, "height": 800}},
            banner_url=banner_url,
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    config = stage8_config(tmp_path)
    session = FakeSession(
        {
            avatar_url: FakeResponse(200, _image_bytes((40, 80, 220), (200, 200), skin=True), {"Content-Type": "image/jpeg"}),
            banner_url: FakeResponse(200, _image_bytes((230, 110, 30), (320, 100)), {"Content-Type": "image/jpeg"}),
        }
    )
    store = ChannelImageStore(
        database,
        config,
        fetcher=ChannelImageFetcher(config, session=session),
        clock=clock,
    )
    avatar = store.observe("ch00000101", avatar_url, kind="avatar")
    banner = store.observe("ch00000101", banner_url, kind="banner")
    assert avatar["status"] == "available" and avatar["asset_sha256"]
    assert banner["status"] == "available" and banner["asset_sha256"]
    blocked = store.observe("ch00000101", "https://evil.example/avatar.jpg", kind="avatar")
    assert blocked["status"] == "blocked_url" and blocked["asset_sha256"] is None

    extractor = ChannelVisualFeatureExtractor(database, config, clock=clock)
    avatar_feature = extractor.extract(
        "ch00000101", int(avatar["id"]), extracted_at=T0 + timedelta(minutes=1)
    )
    banner_feature = extractor.extract(
        "ch00000101", int(banner["id"]), extracted_at=T0 + timedelta(minutes=1)
    )
    assert avatar_feature["status"] == "extracted"
    assert banner_feature["status"] == "extracted"
    assert avatar_feature["created"] is True
    again = extractor.extract(
        "ch00000101", int(avatar["id"]), extracted_at=T0 + timedelta(minutes=2)
    )
    assert again["created"] is False
    with database.session() as db_session:
        rows = db_session.scalars(select(ChannelFeatureRecord)).all()
        assert len(rows) == 2
        assert {row.image_kind for row in rows} == {"avatar", "banner"}
        assert db_session.scalars(select(ChannelVisualMetadata)).one().banner_url == banner_url


def test_collector_enqueues_channel_visual_jobs_when_branding_urls_present(
    monkeypatch, database, repository, clock, tmp_path
):
    monkeypatch.setenv("S8_AUTO_ENQUEUE_ENABLED", "true")
    monkeypatch.setenv("S8_THUMBNAIL_STORAGE_DIR", str(tmp_path / "thumbs"))
    clock.set(T0)
    seed_collector_query(repository)
    video_id = "vid00000111"
    payload = collector_video_payload(video_id, "ch00000111", thumbnails=None)
    client = fake_collector(payload, channel_id="ch00000111")
    client.channels["ch00000111"]["snippet"]["thumbnails"] = {
        "high": {"url": "https://yt3.googleusercontent.com/av=s800", "width": 800, "height": 800}
    }
    client.channels["ch00000111"]["brandingSettings"] = {
        "image": {"bannerExternalUrl": "https://yt3.googleusercontent.com/bn=w2120"}
    }
    Collector(client, repository, make_settings()).discover()
    jobs = AnalysisJobStore(database, clock=clock).list_jobs()
    assert {job["job_type"] for job in jobs} >= {"channel_image_fetch"}
    assert len([job for job in jobs if job["job_type"] == "channel_image_fetch"]) == 2


def test_channel_visual_worker_pipeline_uses_budget_and_produces_features(
    database, repository, clock, tmp_path
):
    clock.set(T0)
    run_id = repository.start_run("channels")
    avatar_url = "https://yt3.googleusercontent.com/worker-avatar=s800"
    repository.upsert_channel(
        ChannelData(
            channel_id="ch00000121",
            title="Worker channel",
            thumbnail_urls={"high": {"url": avatar_url, "width": 800, "height": 800}},
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    config = stage8_config(tmp_path)
    job_store = AnalysisJobStore(database, clock=clock)
    scheduler = Stage8Scheduler(database, config, job_store=job_store, clock=clock)
    queued = scheduler.enqueue_collected_channel("ch00000121")
    assert queued["avatar_job"] is not None
    session = FakeSession(
        {avatar_url: FakeResponse(200, _image_bytes((200, 120, 40), (200, 200)), {"Content-Type": "image/jpeg"})}
    )
    from discovery.patterns import Stage8Worker, build_default_handlers

    handlers = build_default_handlers(
        database,
        config,
        job_store=job_store,
        clock=clock,
        channel_store_factory=lambda: ChannelImageStore(
            database,
            config,
            fetcher=ChannelImageFetcher(config, session=session),
            clock=clock,
        ),
    )
    worker = Stage8Worker(
        database,
        config,
        job_store=job_store,
        handlers=handlers,
        clock=clock,
        worker_id="channel-worker",
        heartbeat_interval=5.0,
    )
    result = worker.run_once()
    assert result is not None and result.status == "completed"
    assert result.job_type == "channel_image_fetch"
    second = worker.run_once()
    assert second is not None and second.status == "completed"
    assert second.job_type == "extract_channel_visual_features"
    with database.session() as db_session:
        assert len(db_session.scalars(select(ChannelFeatureRecord)).all()) == 1
    # Repeating enqueue is idempotent.
    again = scheduler.enqueue_collected_channel("ch00000121")
    assert again["avatar_job"]["created"] is False


def test_cross_niche_features_are_compared_to_controls_and_marked(
    database,
):
    as_of = T0
    published_at = as_of - timedelta(days=2)
    topics = [
        "https://en.wikipedia.org/wiki/Technology",
        "https://en.wikipedia.org/wiki/Education",
        "https://en.wikipedia.org/wiki/Health",
        "https://en.wikipedia.org/wiki/Science",
    ]
    with database.session() as session:
        index = 0
        for topic in topics:
            fast_channel = f"f{index}"
            control_channel = f"c{index}"
            for channel_id, channel_topic in ((fast_channel, topic), (control_channel, topic)):
                session.add(
                    Channel(
                        channel_id=channel_id,
                        title=channel_id,
                        tracked=True,
                        created_at=as_of,
                        updated_at=as_of,
                    )
                )
                session.flush()
                session.add(
                    ChannelSnapshot(
                        channel_id=channel_id,
                        run_id=None,
                        captured_at=as_of,
                        subscriber_count=5000,
                        video_count=50,
                        total_views=100000,
                    )
                )
            for offset in range(2):
                fast_id = f"fast_{index}_{offset}"
                ctrl_id = f"ctrl_{index}_{offset}"
                for video_id, channel_id, fast in (
                    (fast_id, fast_channel, True),
                    (ctrl_id, control_channel, False),
                ):
                    title = "Why this secret changes everything?" if fast else "Plain title"
                    session.add(
                        Video(
                            video_id=video_id,
                            channel_id=channel_id,
                            channel_title=channel_id,
                            title=title,
                            description="desc",
                            published_at=published_at,
                            duration="PT1M",
                            duration_seconds=60,
                            video_url="https://www.youtube.com/watch?v=" + video_id,
                            format="long_form",
                            format_is_estimate=False,
                            created_at=as_of,
                            updated_at=as_of,
                        )
                    )
                    session.flush()
                    session.add(
                        VideoMetadataSnapshot(
                            video_id=video_id,
                            run_id=None,
                            captured_at=as_of - timedelta(hours=1),
                            title=title,
                            description="desc",
                            format="long_form",
                            format_is_estimate=False,
                            channel_id=channel_id,
                            tags=["a"],
                            topic_categories=[channel_topic],
                            default_language="en" if index < 2 else "es",
                        )
                    )
                    session.add(
                        VideoSnapshot(
                            video_id=video_id,
                            captured_at=as_of - timedelta(hours=2),
                            view_count=100,
                        )
                    )
                    session.add(
                        VideoSnapshot(
                            video_id=video_id,
                            captured_at=as_of,
                            view_count=1100 if fast else 110,
                        )
                    )
            index += 1
    cfg = PatternAnalysisConfig(
        min_group_videos=4,
        min_group_channels=3,
        min_support_channels=3,
        bootstrap_iterations=20,
        max_analysis_seconds=30.0,
        holdout_fraction=0.0,
        min_data_confidence=0.0,
        random_seed=42,
    )
    engine = PatternAnalysisEngine(database, cfg, clock=lambda: as_of)
    result = engine.analyze(as_of, cfg)
    assert result.status == "completed"
    hypothesis = next(
        h for h in result.hypotheses
        if (h.get("definition") or {}).get("feature_name") == "title_question_hook"
    )
    assert hypothesis["niche_count"] == 4
    assert hypothesis["language_count"] == 2
    assert hypothesis["is_cross_niche"] is True
    assert hypothesis["evidence_tier"] in {"observed_pattern", "confirmed_association", "preliminary_hypothesis"}
    assert hypothesis["association"]["scope"] == "cross_niche"
    assert hypothesis["supporting_channels"] >= 3
    with database.session() as session:
        row = session.get(PatternHypothesis, int(hypothesis["id"]))
        assert row.niche_count == 4
        assert row.is_cross_niche is True
        assert row.evidence_tier
