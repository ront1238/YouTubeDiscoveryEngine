from __future__ import annotations

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from discovery.database import Database, ThumbnailAsset, VideoThumbnailObservation
from discovery.patterns.features import FeatureStorageError, FeatureStore
from discovery.vision.thumbnails import ThumbnailFetcher, ThumbnailStore
from tests.stage81_helpers import (
    FakeResponse,
    FakeSession,
    db_counts,
    make_jpeg,
    sample_thumbnails,
    seed_video,
    stage8_config,
)

UTC = timezone.utc
VIDEO_ID = "vid00000001"


def test_backdated_thumbnail_url_metadata_is_not_hidden_by_future_observation(
    repository, clock
):
    later = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    earlier = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock.set(later)
    seed_video(repository, thumbnail_urls=sample_thumbnails(VIDEO_ID))
    clock.set(earlier)
    seed_video(repository, thumbnail_urls=sample_thumbnails(VIDEO_ID))

    with repository.db.session() as session:
        rows = session.query(VideoThumbnailObservation).all()
        assert len(rows) == 6
        historical = (
            session.query(VideoThumbnailObservation)
            .filter(VideoThumbnailObservation.observed_at <= earlier)
            .all()
        )
        assert len(historical) == 3
        assert {row.variant for row in historical} == {"default", "high", "maxres"}


def test_thumbnail_feature_input_as_of_is_scoped_to_the_video_not_shared_asset_history(
    database, repository, clock, tmp_path
):
    first_video = "vid00000031"
    second_video = "vid00000032"
    seed_video(repository, video_id=first_video, channel_id="channel00031")
    seed_video(repository, video_id=second_video, channel_id="channel00032")
    t_first = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t_second = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    body = make_jpeg(320, 180)
    first_url = f"https://i.ytimg.com/vi/{first_video}/maxresdefault.jpg"
    second_url = f"https://i.ytimg.com/vi/{second_video}/maxresdefault.jpg"
    config = stage8_config(tmp_path)
    session = FakeSession(
        {
            first_url: FakeResponse(200, body, {"Content-Type": "image/jpeg"}),
            second_url: FakeResponse(200, body, {"Content-Type": "image/jpeg"}),
        }
    )
    store = ThumbnailStore(
        database,
        config,
        fetcher=ThumbnailFetcher(config, session=session),
        clock=clock,
    )
    first_obs = store.observe(first_video, first_url, observed_at=t_first)
    second_obs = store.observe(second_video, second_url, observed_at=t_second)
    # Identical bytes share one content-addressed asset, but each video has its
    # own first-observation time.
    assert first_obs["asset_sha256"] == second_obs["asset_sha256"]
    asset_sha = str(second_obs["asset_sha256"])
    features = FeatureStore(database, clock=clock)
    base = dict(
        video_id=second_video,
        feature_type="perceptual_hash",
        feature_version="phash-v1",
        algorithm_version="dhash-1",
        source_kind="thumbnail_asset",
        source_hash=asset_sha,
        thumbnail_asset_sha256=asset_sha,
        thumbnail_observation_id=int(second_obs["id"]),
        extracted_at=t_second,
        result={"hash": "abc"},
    )
    with pytest.raises(FeatureStorageError, match="first observation"):
        features.save_feature(**{**base, "input_as_of": t_first})
    saved = features.save_feature(**base)
    assert saved["input_as_of"] == t_second
    # Nothing is visible before the second video's own first observation.
    assert (
        features.get_latest_feature(
            second_video,
            "perceptual_hash",
            as_of=t_second - timedelta(minutes=1),
        )
        is None
    )


def test_future_thumbnail_observation_and_feature_are_excluded_from_as_of(
    database, repository, clock
):
    seed_video(repository)
    t1 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    features = FeatureStore(database, clock=clock)
    saved = features.save_feature(
        video_id=VIDEO_ID,
        feature_type="metadata_text_stats",
        feature_version="v1",
        algorithm_version="a1",
        source_kind="manual",
        source_hash="a" * 64,
        result={"title": "future"},
        extracted_at=t2,
        input_as_of=t1,
    )
    assert saved["created"] is True
    assert features.get_latest_feature(VIDEO_ID, "metadata_text_stats", as_of=t1) is None
    assert features.list_features(video_id=VIDEO_ID, as_of=t1) == []
    assert (
        features.get_latest_feature(VIDEO_ID, "metadata_text_stats", as_of=t2)["id"]
        == saved["id"]
    )


def test_concurrent_observe_same_content_keeps_one_asset_and_valid_file(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(320, 180)
    url = f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg"
    config = stage8_config(tmp_path)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    results: list[dict] = []
    lock = threading.Lock()

    def worker() -> None:
        local_db = Database(database.url)
        local_clock = clock
        try:
            local_session = FakeSession(
                {url: FakeResponse(200, body, {"Content-Type": "image/jpeg"})}
            )
            local_store = ThumbnailStore(
                local_db,
                config,
                fetcher=ThumbnailFetcher(config, session=local_session),
                clock=local_clock,
            )
            barrier.wait(timeout=10)
            result = local_store.observe(VIDEO_ID, url)
            with lock:
                results.append(result)
        except BaseException as exc:  # pragma: no cover - diagnostics
            with lock:
                errors.append(exc)
        finally:
            local_db.dispose()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: worker(), range(2)))
    assert errors == []
    assert len(results) == 2
    assert {item["asset_sha256"] for item in results} == {
        hashlib.sha256(body).hexdigest()
    }
    assert db_counts(database, ThumbnailAsset) == 1
    assert db_counts(database, VideoThumbnailObservation) == 2
    config_store = ThumbnailStore(
        database,
        config,
        fetcher=ThumbnailFetcher(config, session=FakeSession()),
        clock=clock,
    )
    asset = config_store.list_assets()[0]
    path = tmp_path / "thumbs" / str(asset["relative_path"])
    assert path.is_file()
    assert config_store.file_store.verify(str(asset["relative_path"]), str(asset["sha256"]))
