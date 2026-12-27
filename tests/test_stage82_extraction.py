from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from discovery.database import VideoData, VideoStats
from discovery.patterns.adapters import DisabledVisionAdapter
from discovery.patterns.extractors import (
    AssetIntegrityError,
    ExtractionVersions,
    FEATURE_IMAGE_COLOR_STATS,
    FEATURE_IMAGE_PERCEPTUAL_HASH,
    FEATURE_METADATA_TEXT_STATS,
    FeatureExtractionError,
    FeatureExtractionService,
    compute_color_stats,
    compute_dhash,
    compute_text_stats,
)
from discovery.patterns.features import FeatureStore
from discovery.vision.thumbnails import ThumbnailFetcher, ThumbnailStore
from tests.stage81_helpers import (
    FakeResponse,
    FakeSession,
    UTC_THUMBNAIL_URL,
    UTC_VIDEO_ID,
    make_jpeg,
    seed_video,
    stage8_config,
)

UTC = timezone.utc
VIDEO_ID = UTC_VIDEO_ID
T1 = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
T2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _observe(
    database,
    repository,
    clock,
    tmp_path,
    *,
    body: bytes | None = None,
    observed_at: datetime = T1,
    video_id: str = VIDEO_ID,
    url: str = UTC_THUMBNAIL_URL,
):
    seed_video(repository, video_id=video_id, description="desc", topic_categories=("t",))
    payload = body if body is not None else make_jpeg(320, 180)
    config = stage8_config(tmp_path)
    session = FakeSession(
        {url: FakeResponse(200, payload, {"Content-Type": "image/jpeg"})}
    )
    store = ThumbnailStore(
        database,
        config,
        fetcher=ThumbnailFetcher(config, session=session),
        clock=clock,
    )
    return store.observe(video_id, url, observed_at=observed_at)


def _gradient_png() -> bytes:
    import random

    rng = random.Random(42)
    image = Image.new("RGB", (64, 48))
    for y in range(48):
        for x in range(64):
            image.putpixel(
                (x, y),
                (rng.randrange(256), rng.randrange(256), rng.randrange(256)),
            )
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_thumbnail_features_are_deterministic_factual_and_idempotent(
    database, repository, clock, tmp_path
):
    observation = _observe(database, repository, clock, tmp_path)
    config = stage8_config(tmp_path)
    service = FeatureExtractionService(database, config, clock=clock)
    first = service.extract_thumbnail_features(VIDEO_ID, extracted_at=T1)
    assert first.status == "extracted"
    assert first.observation_id == observation["id"]
    assert first.source_hash == observation["asset_sha256"]
    assert {item["feature_type"] for item in first.features} == {
        FEATURE_IMAGE_PERCEPTUAL_HASH,
        FEATURE_IMAGE_COLOR_STATS,
    }
    for feature in first.features:
        assert feature["created"] is True
        assert feature["source_kind"] == "thumbnail_asset"
        assert feature["source_hash"] == observation["asset_sha256"]
        assert feature["thumbnail_asset_sha256"] == observation["asset_sha256"]
        assert feature["thumbnail_observation_id"] == observation["id"]
        assert feature["extracted_at"] == T1
        assert feature["input_as_of"] == T1
        assert feature["strict_as_of_eligible"] is True
        assert feature["confidence"] is None
        assert feature["provenance"]["feature_class"] == "factual"
        assert feature["provenance"]["interpretation"] is None
        assert feature["provenance"]["pillow_version"]
        assert feature["provenance"]["thumbnail_observation_id"] == observation["id"]

    # Repeated extraction is idempotent: no duplicate rows, same ids/results.
    second = service.extract_thumbnail_features(VIDEO_ID, extracted_at=T2)
    assert [item["created"] for item in second.features] == [False, False]
    assert {item["id"] for item in second.features} == {
        item["id"] for item in first.features
    }
    store = FeatureStore(database, clock=clock)
    assert store.count_features(video_id=VIDEO_ID) == 2

    # Independent algorithm check on a real image with gradients.
    with Image.open(BytesIO(_gradient_png())) as image:
        hash_a = compute_dhash(image)
        hash_b = compute_dhash(image)
        stats = compute_color_stats(image)
    assert hash_a == hash_b and len(hash_a) == 16
    assert hash_a != "0" * 16
    assert stats["width"] == 64 and stats["height"] == 48
    assert len(stats["mean_rgb"]) == 3 and len(stats["std_rgb"]) == 3
    assert stats["mean_saturation"] > 0
    # A solid single-color image has a monotonically zero-gradient dHash.
    with Image.new("RGB", (64, 48), (10, 20, 30)) as solid:
        assert compute_dhash(solid) == "0" * 16


def test_reextraction_after_algorithm_version_change_appends_new_rows_only(
    database, repository, clock, tmp_path
):
    _observe(database, repository, clock, tmp_path)
    config = stage8_config(tmp_path)
    base_versions = ExtractionVersions()
    v1 = FeatureExtractionService(
        database, config, clock=clock, versions=base_versions
    ).extract_thumbnail_features(VIDEO_ID, extracted_at=T1)
    bumped = dataclasses.replace(
        base_versions,
        image_hash_feature_version="dhash64-v2",
        image_hash_algorithm_version="pillow-dhash-8x8-2.0",
    )
    assert bumped.feature_set_key() != base_versions.feature_set_key()
    v2 = FeatureExtractionService(
        database, config, clock=clock, versions=bumped
    ).extract_thumbnail_features(VIDEO_ID, extracted_at=T2)
    created_types = {
        item["feature_type"]: item["created"] for item in v2.features
    }
    assert created_types == {
        FEATURE_IMAGE_PERCEPTUAL_HASH: True,
        FEATURE_IMAGE_COLOR_STATS: False,
    }
    store = FeatureStore(database, clock=clock)
    features = store.list_features(video_id=VIDEO_ID)
    assert len(features) == 3
    hashes = [
        item
        for item in features
        if item["feature_type"] == FEATURE_IMAGE_PERCEPTUAL_HASH
    ]
    assert {item["feature_version"] for item in hashes} == {
        "dhash64-v1",
        "dhash64-v2",
    }
    assert hashes[0]["result"] == hashes[1]["result"]
    assert hashes[0]["id"] != hashes[1]["id"]
    assert hashes[0]["algorithm_version"] == "pillow-dhash-8x8-1.0"
    assert hashes[1]["algorithm_version"] == "pillow-dhash-8x8-2.0"


def test_metadata_text_stats_preserve_unknown_as_null_and_facts_only(
    database, repository, clock, tmp_path
):
    seed_video(
        repository,
        video_id=VIDEO_ID,
        title="Hello world",
        description=None,
        topic_categories=None,
    )
    config = stage8_config(tmp_path)
    service = FeatureExtractionService(database, config, clock=clock)
    outcome = service.extract_metadata_features(VIDEO_ID, extracted_at=T2)
    assert outcome.status == "extracted"
    assert outcome.source_kind == "metadata_snapshot"
    feature = outcome.features[0]
    assert feature["feature_type"] == FEATURE_METADATA_TEXT_STATS
    assert feature["source_kind"] == "metadata_snapshot"
    assert feature["strict_as_of_eligible"] is True
    assert feature["input_as_of"] <= feature["extracted_at"]
    assert feature["result"]["title_char_count"] == len("Hello world")
    assert feature["result"]["title_word_count"] == 2
    assert feature["result"]["description_char_count"] is None
    assert feature["result"]["description_word_count"] is None
    assert feature["result"]["description_line_count"] is None
    assert feature["result"]["tags_count"] is None
    assert feature["result"]["topic_categories_count"] is None
    assert feature["provenance"]["feature_class"] == "factual"
    assert feature["provenance"]["interpretation"] is None
    assert feature["provenance"]["metadata_snapshot_id"] == outcome.snapshot_id
    # Idempotent re-extraction.
    again = service.extract_metadata_features(VIDEO_ID, extracted_at=T2)
    assert again.features[0]["created"] is False
    assert FeatureStore(database, clock=clock).count_features(video_id=VIDEO_ID) == 1

    # Explicit empty values are known-empty (0), never conflated with NULL.
    other_video = "vid00000041"
    run_id = repository.start_run("stage82_metadata")
    repository.upsert_video(
        VideoData(
            video_id=other_video,
            channel_id="channel00041",
            title="Empty description",
            description="",
            topic_categories=(),
            tags=("tag-one", "tag-two"),
            stats=VideoStats(10, 1, 0),
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    empty_outcome = service.extract_metadata_features(
        other_video, extracted_at=T2
    )
    result = empty_outcome.features[0]["result"]
    assert result["description_char_count"] == 0
    assert result["description_word_count"] == 0
    assert result["description_line_count"] == 0
    assert result["topic_categories_count"] == 0
    assert result["tags_count"] == 2
    assert compute_text_stats("a b\nc") == {
        "char_count": 5,
        "word_count": 3,
        "line_count": 2,
    }
    assert compute_text_stats(None) == {
        "char_count": None,
        "word_count": None,
        "line_count": None,
    }


def test_extraction_as_of_does_not_leak_future_observation_or_snapshot(
    database, repository, clock, tmp_path
):
    observation = _observe(
        database, repository, clock, tmp_path, observed_at=T2
    )
    config = stage8_config(tmp_path)
    service = FeatureExtractionService(database, config, clock=clock)
    earlier = T2 - timedelta(hours=1)
    skipped = service.extract_thumbnail_features(
        VIDEO_ID, extracted_at=earlier
    )
    assert skipped.status == "skipped_missing_source"
    assert skipped.features == ()
    with pytest.raises(FeatureExtractionError, match="observation") as excinfo:
        service.extract_thumbnail_features(
            VIDEO_ID,
            observation_id=int(observation["id"]),
            extracted_at=earlier,
        )
    assert excinfo.value.retryable is False
    # Metadata snapshot from seed_video was captured at repository clock time
    # (2026-01-01 12:00 fixture default), which is T2; earlier cut must skip it.
    assert repository.now() == T2
    skipped_meta = service.extract_metadata_features(
        VIDEO_ID, extracted_at=earlier
    )
    assert skipped_meta.status == "skipped_missing_source"
    assert skipped_meta.features == ()
    with pytest.raises(FeatureExtractionError, match="snapshot") as meta_exc:
        service.extract_metadata_features(
            VIDEO_ID,
            snapshot_id=1,
            extracted_at=earlier,
        )
    assert meta_exc.value.retryable is False
    # At T2 both sources become visible.
    extracted = service.extract_thumbnail_features(VIDEO_ID, extracted_at=T2)
    assert extracted.status == "extracted"
    meta = service.extract_metadata_features(VIDEO_ID, extracted_at=T2)
    assert meta.status == "extracted"
    store = FeatureStore(database, clock=clock)
    assert store.get_latest_feature(VIDEO_ID, FEATURE_IMAGE_COLOR_STATS, as_of=earlier) is None
    assert (
        store.get_latest_feature(VIDEO_ID, FEATURE_IMAGE_COLOR_STATS, as_of=T2)["id"]
        == [
            item
            for item in extracted.features
            if item["feature_type"] == FEATURE_IMAGE_COLOR_STATS
        ][0]["id"]
    )
    assert store.get_latest_feature(VIDEO_ID, FEATURE_METADATA_TEXT_STATS, as_of=earlier) is None
    assert (
        store.get_latest_feature(VIDEO_ID, FEATURE_METADATA_TEXT_STATS, as_of=T2)["id"]
        == meta.features[0]["id"]
    )


def test_extraction_rejects_missing_or_corrupt_thumbnail_asset_without_features(
    database, repository, clock, tmp_path
):
    observation = _observe(database, repository, clock, tmp_path)
    config = stage8_config(tmp_path)
    service = FeatureExtractionService(database, config, clock=clock)
    asset = service.file_store.resolve(
        f"{str(observation['asset_sha256'])[:2]}/{str(observation['asset_sha256'])[2:4]}/{observation['asset_sha256']}.jpg"
    )
    assert asset.is_file()
    asset.write_bytes(b"corrupted bytes on disk")
    with pytest.raises(AssetIntegrityError) as excinfo:
        service.extract_thumbnail_features(VIDEO_ID, extracted_at=T1)
    assert excinfo.value.code == "thumbnail_asset_corrupt"
    assert excinfo.value.retryable is True
    asset.unlink()
    with pytest.raises(AssetIntegrityError) as missing_exc:
        service.extract_thumbnail_features(VIDEO_ID, extracted_at=T1)
    assert missing_exc.value.code == "thumbnail_asset_file_missing"
    assert FeatureStore(database, clock=clock).count_features(video_id=VIDEO_ID) == 0


def test_extraction_missing_video_and_disabled_vision_adapter_fallback(
    database, repository, clock, tmp_path
):
    config = stage8_config(tmp_path)
    service = FeatureExtractionService(database, config, clock=clock)
    with pytest.raises(LookupError):
        service.extract_thumbnail_features("missing_video", extracted_at=T1)
    with pytest.raises(LookupError):
        service.extract_metadata_features("missing_video", extracted_at=T1)

    class SpyAdapter:
        enabled = True
        name = "spy"
        calls = 0

        def extract(self, image):
            self.calls += 1
            return {"label": "should not be used"}

    spy = SpyAdapter()
    _observe(database, repository, clock, tmp_path)
    disabled_service = FeatureExtractionService(
        database, config, clock=clock, vision_adapter=spy
    )
    outcome = disabled_service.extract_thumbnail_features(VIDEO_ID, extracted_at=T1)
    assert outcome.status == "extracted"
    assert outcome.vision_adapter_status == "disabled"
    assert spy.calls == 0
    assert FeatureStore(database, clock=clock).count_features(video_id=VIDEO_ID) == 2

    enabled_config = stage8_config(tmp_path, vision_adapter_enabled=True)
    with pytest.raises(Exception):
        DisabledVisionAdapter().extract(object())
    fallback_service = FeatureExtractionService(
        database,
        enabled_config,
        clock=clock,
        vision_adapter=DisabledVisionAdapter(),
    )
    fallback = fallback_service.extract_thumbnail_features(VIDEO_ID, extracted_at=T2)
    assert fallback.status == "extracted"
    assert fallback.vision_adapter_status == "disabled_fallback"

    class UnavailableAdapter:
        enabled = True
        name = "unavailable"

        def extract(self, image):
            from discovery.patterns.adapters import VisionAdapterUnavailable

            raise VisionAdapterUnavailable("not installed")

    unavailable_service = FeatureExtractionService(
        database,
        enabled_config,
        clock=clock,
        vision_adapter=UnavailableAdapter(),
    )
    unavailable = unavailable_service.extract_thumbnail_features(
        VIDEO_ID, extracted_at=T2
    )
    assert unavailable.vision_adapter_status == "unavailable_fallback"
    # No fake adapter feature was persisted; only the two factual local ones.
    assert FeatureStore(database, clock=clock).count_features(video_id=VIDEO_ID) == 2
