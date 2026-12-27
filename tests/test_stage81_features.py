from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone

import pytest

from discovery.patterns.features import (
    FeatureConflictError,
    FeatureStorageError,
    FeatureStore,
)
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
SHA_A = "a" * 64
SHA_B = "b" * 64


def _thumbnail_observation(
    database,
    repository,
    clock,
    tmp_path,
    *,
    observed_at: datetime,
    video_id: str = VIDEO_ID,
    channel_id: str = "channel00001",
    body: bytes | None = None,
    url: str = UTC_THUMBNAIL_URL,
    variant: str = "maxres",
    seed: bool = True,
) -> dict:
    if seed:
        seed_video(repository, video_id=video_id, channel_id=channel_id)
    payload = body or make_jpeg(320, 180)
    config = stage8_config(tmp_path)
    session = FakeSession(
        {url: FakeResponse(200, payload, {"Content-Type": "image/jpeg"})}
    )
    store = ThumbnailStore(
        database, config, fetcher=ThumbnailFetcher(config, session=session), clock=clock
    )
    observation = store.observe(video_id, url, variant=variant, observed_at=observed_at)
    assert observation["status"] == "available"
    return observation


def _thumb_base(observation: dict, **overrides) -> dict:
    asset_sha = str(observation["asset_sha256"])
    values = dict(
        video_id=VIDEO_ID,
        feature_type="perceptual_hash",
        feature_version="phash-v1",
        algorithm_version="dhash-1.0",
        source_kind="thumbnail_asset",
        source_hash=asset_sha,
        thumbnail_asset_sha256=asset_sha,
        thumbnail_observation_id=int(observation["id"]),
        result={"hash": "deadbeef"},
    )
    values.update(overrides)
    return values


def test_save_feature_persists_provenance_observation_and_is_idempotent(
    database, repository, clock, tmp_path
):
    observed_at = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    observation = _thumbnail_observation(
        database, repository, clock, tmp_path, observed_at=observed_at
    )
    asset_sha = str(observation["asset_sha256"])
    store = FeatureStore(database, clock=clock)
    extracted = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    source_time = datetime(2026, 1, 1, 11, 30, tzinfo=UTC)
    result = {"hash": "deadbeef", "bits": 64, "labels": ["face", "text"]}
    saved = store.save_feature(
        video_id=VIDEO_ID,
        feature_type="perceptual_hash",
        feature_version="phash-v1",
        algorithm_version="dhash-1.0",
        source_kind="thumbnail_asset",
        source_hash=asset_sha,
        thumbnail_asset_sha256=asset_sha,
        thumbnail_observation_id=int(observation["id"]),
        result=result,
        extracted_at=extracted,
        input_as_of=source_time,
        confidence=0.875,
        provenance={"asset_sha256": asset_sha, "parameters": {"size": 8}},
    )
    assert saved["created"] is True
    assert saved["video_id"] == VIDEO_ID
    assert saved["feature_type"] == "perceptual_hash"
    assert saved["feature_version"] == "phash-v1"
    assert saved["algorithm_version"] == "dhash-1.0"
    assert saved["source_kind"] == "thumbnail_asset"
    assert saved["source_ref"] == asset_sha
    assert saved["source_hash"] == asset_sha
    assert saved["thumbnail_asset_sha256"] == asset_sha
    assert saved["thumbnail_observation_id"] == observation["id"]
    assert saved["extracted_at"] == extracted
    assert saved["input_as_of"] == source_time
    assert saved["strict_as_of_eligible"] is True
    assert saved["confidence"] == 0.875
    assert saved["result"] == result
    assert saved["provenance"] == {"asset_sha256": asset_sha, "parameters": {"size": 8}}
    canonical = json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    assert saved["result_hash"] == hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    duplicate = store.save_feature(
        video_id=VIDEO_ID,
        feature_type="perceptual_hash",
        feature_version="phash-v1",
        algorithm_version="dhash-1.0",
        source_kind="thumbnail_asset",
        source_hash=asset_sha,
        thumbnail_asset_sha256=asset_sha,
        thumbnail_observation_id=int(observation["id"]),
        result={"labels": ["face", "text"], "bits": 64, "hash": "deadbeef"},
        provenance={"ignored": "on duplicate"},
    )
    assert duplicate["created"] is False
    assert duplicate["id"] == saved["id"]
    assert duplicate["provenance"] == saved["provenance"]
    assert store.count_features(video_id=VIDEO_ID) == 1
    assert store.get_feature(int(saved["id"]))["result"] == result

    with pytest.raises(FeatureConflictError):
        store.save_feature(
            **{
                **_thumb_base(observation),
                "result": {"hash": "different"},
            }
        )
    assert store.count_features(video_id=VIDEO_ID) == 1


def test_feature_versioning_algorithm_versioning_and_source_changes_append_rows(
    database, repository, clock, tmp_path
):
    observed_at = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    observation = _thumbnail_observation(
        database, repository, clock, tmp_path, observed_at=observed_at
    )
    asset_sha = str(observation["asset_sha256"])
    store = FeatureStore(database, clock=clock)
    base = dict(
        video_id=VIDEO_ID,
        feature_type="ocr",
        feature_version="ocr-v1",
        algorithm_version="engine-1.0",
        source_kind="thumbnail_asset",
        source_hash=asset_sha,
        thumbnail_asset_sha256=asset_sha,
        thumbnail_observation_id=int(observation["id"]),
        result={"text": "hello", "blocks": 1},
        extracted_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    )
    v1 = store.save_feature(**base)
    assert v1["input_as_of"] == observed_at  # default = first observation time
    algo_v2 = store.save_feature(
        **{**base, "algorithm_version": "engine-2.0", "result": {"text": "hello!", "blocks": 1}}
    )
    feature_v2 = store.save_feature(
        **{**base, "feature_version": "ocr-v2", "result": {"text": "hello", "lines": 1}}
    )
    source_v2 = store.save_feature(
        **{
            **base,
            "source_hash": SHA_B,
            "thumbnail_asset_sha256": None,
            "thumbnail_observation_id": None,
            "source_kind": "manual",
            "result": {"text": "other"},
            "input_as_of": datetime(2026, 1, 1, 11, 30, tzinfo=UTC),
        }
    )
    assert {v1["created"], algo_v2["created"], feature_v2["created"], source_v2["created"]} == {True}
    assert len({v1["id"], algo_v2["id"], feature_v2["id"], source_v2["id"]}) == 4
    assert store.count_features(video_id=VIDEO_ID, feature_type="ocr") == 4

    # Source change scoped to thumbnails: same versions, different observation -> new row.
    second = _thumbnail_observation(
        database,
        repository,
        clock,
        tmp_path,
        observed_at=datetime(2026, 1, 1, 11, 30, tzinfo=UTC),
        seed=False,
        body=make_jpeg(320, 180, extra=b"second"),
        url=f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg",
        variant="high",
    )
    second_sha = str(second["asset_sha256"])
    assert second_sha != asset_sha
    changed_source = store.save_feature(
        **{
            **base,
            "source_hash": second_sha,
            "thumbnail_asset_sha256": second_sha,
            "thumbnail_observation_id": int(second["id"]),
        }
    )
    assert changed_source["created"] is True
    assert changed_source["input_as_of"] == datetime(2026, 1, 1, 11, 30, tzinfo=UTC)
    assert store.count_features(video_id=VIDEO_ID, feature_type="ocr") == 5
    by_sha = store.list_features(video_id=VIDEO_ID, feature_type="ocr", thumbnail_asset_sha256=second_sha)
    assert [item["id"] for item in by_sha] == [changed_source["id"]]


def test_feature_as_of_and_latest_selection(database, repository, clock):
    seed_video(repository)
    store = FeatureStore(database, clock=clock)
    t1 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    t3 = datetime(2026, 1, 1, 14, 0, tzinfo=UTC)
    first = store.save_feature(
        video_id=VIDEO_ID,
        feature_type="visual_category",
        feature_version="visual-cat-v1",
        algorithm_version="rules-1",
        source_kind="manual",
        source_hash=SHA_A,
        result={"label": "face_closeup"},
        extracted_at=t1,
        input_as_of=t1 - timedelta(hours=1),
        confidence=0.6,
    )
    second = store.save_feature(
        video_id=VIDEO_ID,
        feature_type="visual_category",
        feature_version="visual-cat-v1",
        algorithm_version="rules-1",
        source_kind="manual",
        source_hash=SHA_B,
        result={"label": "text_overlay"},
        extracted_at=t2,
        input_as_of=t1 + timedelta(minutes=30),
        confidence=0.8,
    )
    third = store.save_feature(
        video_id=VIDEO_ID,
        feature_type="visual_category",
        feature_version="visual-cat-v2",
        algorithm_version="rules-2",
        source_kind="manual",
        source_hash=SHA_B,
        result={"label": "text_overlay_v2"},
        extracted_at=t3,
        input_as_of=t2,
        confidence=0.9,
    )
    assert first["strict_as_of_eligible"] is True
    assert store.get_latest_feature(VIDEO_ID, "visual_category", as_of=t1)["id"] == first["id"]
    at_mid = store.get_latest_feature(VIDEO_ID, "visual_category", as_of=t2, feature_version="visual-cat-v1")
    assert at_mid["id"] == second["id"]
    at_t3 = store.get_latest_feature(VIDEO_ID, "visual_category", as_of=t3)
    assert at_t3["id"] == third["id"]
    assert store.get_latest_feature(VIDEO_ID, "visual_category", as_of=t2, algorithm_version="rules-2") is None
    assert store.get_latest_feature(VIDEO_ID, "visual_category", as_of=t1 + timedelta(minutes=45))["id"] == first["id"]
    visible_ids = [item["id"] for item in store.list_features(video_id=VIDEO_ID, as_of=t2)]
    assert visible_ids == [first["id"], second["id"]]
    assert store.get_latest_feature(VIDEO_ID, "visual_category")["id"] == third["id"]


def test_feature_with_unknown_source_time_is_marked_and_excluded_from_as_of(
    database, repository, clock
):
    seed_video(repository)
    store = FeatureStore(database, clock=clock)
    t1 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    unknown = store.save_feature(
        video_id=VIDEO_ID,
        feature_type="image_description",
        feature_version="desc-v1",
        algorithm_version="manual-1",
        source_kind="manual",
        source_hash=SHA_A,
        result={"text": "source time unknown"},
        extracted_at=t1,
    )
    assert unknown["input_as_of"] is None
    assert unknown["strict_as_of_eligible"] is False
    # Visible for non-historical reads.
    assert store.get_latest_feature(VIDEO_ID, "image_description")["id"] == unknown["id"]
    # Hidden from every strict as_of query, even long after extraction.
    assert store.get_latest_feature(VIDEO_ID, "image_description", as_of=t2) is None
    assert store.list_features(video_id=VIDEO_ID, as_of=t2) == []
    assert [item["id"] for item in store.list_features(video_id=VIDEO_ID)] == [unknown["id"]]


def test_thumbnail_feature_time_consistency_with_observation(database, repository, clock, tmp_path):
    first_observed = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    observation = _thumbnail_observation(
        database, repository, clock, tmp_path, observed_at=first_observed
    )
    store = FeatureStore(database, clock=clock)
    base = _thumb_base(
        observation,
        feature_type="ocr",
        extracted_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
    )
    # Fake older source time: before the first observation of the image.
    with pytest.raises(FeatureStorageError, match="first observation"):
        store.save_feature(
            **{**base, "input_as_of": first_observed - timedelta(seconds=1)}
        )
    # Fake future source time: later than extraction.
    with pytest.raises(FeatureStorageError, match="later than extracted_at"):
        store.save_feature(
            **{**base, "input_as_of": datetime(2026, 1, 1, 12, 0, 1, tzinfo=UTC)}
        )
    # Feature extracted before the image was observed.
    with pytest.raises(FeatureStorageError, match="precede"):
        store.save_feature(
            **{
                **base,
                "extracted_at": first_observed - timedelta(seconds=1),
                "input_as_of": first_observed - timedelta(seconds=2),
            }
        )
    # Valid boundary: input_as_of == first observation, extracted_at == input_as_of.
    boundary = store.save_feature(
        **{
            **base,
            "extracted_at": first_observed,
            "input_as_of": first_observed,
        }
    )
    assert boundary["strict_as_of_eligible"] is True
    assert boundary["input_as_of"] == first_observed
    # At as_of before observation nothing is visible; at observation time it is.
    assert store.get_latest_feature(
        VIDEO_ID, "ocr", as_of=first_observed - timedelta(seconds=1)
    ) is None
    assert store.get_latest_feature(VIDEO_ID, "ocr", as_of=first_observed)["id"] == boundary["id"]


def test_thumbnail_feature_requires_matching_successful_observation(
    database, repository, clock, tmp_path
):
    first_observed = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    observation = _thumbnail_observation(
        database, repository, clock, tmp_path, observed_at=first_observed
    )
    asset_sha = str(observation["asset_sha256"])
    store = FeatureStore(database, clock=clock)
    # Missing observation id.
    with pytest.raises(FeatureStorageError, match="thumbnail_observation_id"):
        store.save_feature(
            **{
                **_thumb_base(observation),
                "thumbnail_observation_id": None,
            }
        )
    # Observation does not exist.
    with pytest.raises(LookupError):
        store.save_feature(
            **{**_thumb_base(observation), "thumbnail_observation_id": 999999}
        )
    # Observation id belongs to another video (or asset mismatch).
    other_observed = first_observed
    other_obs = _thumbnail_observation(
        database,
        repository,
        clock,
        tmp_path,
        observed_at=other_observed,
        video_id="vid00000002",
        channel_id="channel00002",
        body=make_jpeg(320, 180, extra=b"other"),
        url="https://i.ytimg.com/vi/vid00000002/maxresdefault.jpg",
    )
    with pytest.raises(LookupError):
        store.save_feature(
            **{
                **_thumb_base(observation),
                "thumbnail_observation_id": int(other_obs["id"]),
            }
        )
    with pytest.raises(LookupError):
        store.save_feature(
            **{
                **_thumb_base(observation),
                "video_id": "vid00000002",
                "thumbnail_observation_id": int(other_obs["id"]),
                "source_hash": asset_sha,
                "thumbnail_asset_sha256": asset_sha,
            }
        )
    assert store.count_features() == 0


def test_feature_validation_rejects_invalid_versions_sources_results_and_links(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    store = FeatureStore(database, clock=clock)
    valid = dict(
        video_id=VIDEO_ID,
        feature_type="image_embedding",
        feature_version="clip-v1",
        algorithm_version="onnx-1.0",
        source_kind="external",
        source_hash=SHA_A,
        result={"vector": [0.1, 0.2]},
        input_as_of=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        extracted_at=datetime(2026, 1, 1, 11, 0, tzinfo=UTC),
    )
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "feature_type": "Bad Type"})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "feature_version": "v1 space"})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "source_kind": "unknown"})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "source_hash": "not-a-sha"})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "thumbnail_asset_sha256": SHA_A})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "thumbnail_observation_id": 1})
    with pytest.raises(FeatureStorageError):
        store.save_feature(
            **{**valid, "source_kind": "thumbnail_asset", "thumbnail_asset_sha256": None}
        )
    with pytest.raises(FeatureStorageError, match="later than extracted_at"):
        store.save_feature(
            **{**valid, "input_as_of": datetime(2026, 1, 1, 11, 0, 1, tzinfo=UTC)}
        )
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "confidence": 1.1})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "confidence": True})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "confidence": math.nan})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "result": {"bad": math.inf}})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "result": {"not": object()}})
    with pytest.raises(FeatureStorageError):
        store.save_feature(**{**valid, "provenance": ["not", "object"]})
    with pytest.raises(LookupError):
        store.save_feature(**{**valid, "video_id": "missing_video"})
    observation = _thumbnail_observation(
        database,
        repository,
        clock,
        tmp_path,
        observed_at=datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        seed=False,
    )
    asset_sha = str(observation["asset_sha256"])
    with pytest.raises(LookupError):
        store.save_feature(
            **{
                **_thumb_base(observation),
                "source_hash": SHA_A,
                "thumbnail_asset_sha256": SHA_A,
                "extracted_at": datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
            }
        )
    assert store.count_features() == 0

    saved = store.save_feature(**valid)
    assert saved["created"] is True
    assert saved["strict_as_of_eligible"] is True
    assert store.get_feature(999999) is None
    assert store.list_features(video_id="missing_video") == []


def test_feature_store_supports_future_feature_types_without_schema_changes(
    database, repository, clock
):
    seed_video(repository)
    store = FeatureStore(database, clock=clock)
    future_types = {
        "ocr": {"blocks": [{"text": "hello", "confidence": 0.9}]},
        "perceptual_hash": {"phash": "0123456789abcdef"},
        "image_embedding": {"vector": [0.1] * 8, "dim": 8},
        "visual_category": {"label": "reaction", "score": 0.7},
        "image_description": {"text": "A person pointing at a red arrow"},
    }
    for index, (feature_type, result) in enumerate(future_types.items()):
        saved = store.save_feature(
            video_id=VIDEO_ID,
            feature_type=feature_type,
            feature_version=f"{feature_type}-v1",
            algorithm_version="test-1",
            source_kind="manual",
            source_hash=hashlib.sha256(str(index).encode()).hexdigest(),
            result=result,
            confidence=0.5,
        )
        assert saved["created"] is True
    assert store.count_features(video_id=VIDEO_ID) == len(future_types)
    assert {item["feature_type"] for item in store.list_features(video_id=VIDEO_ID)} == set(future_types)
