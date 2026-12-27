from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from PIL import Image, ImageFile
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError

from discovery.database import ThumbnailAsset, VideoThumbnailObservation
from discovery.patterns.config import Stage8Config
from discovery.vision.images import (
    ImageInspectionError,
    extension_for_format,
    inspect_image,
    normalize_mime_type,
)
from discovery.vision.thumbnails import (
    ALLOWED_THUMBNAIL_HOSTS,
    AVAILABLE,
    BLOCKED_URL,
    HTTP_ERROR,
    INVALID_IMAGE,
    MISSING,
    NETWORK_ERROR,
    NOT_MODIFIED,
    THUMBNAIL_STATUSES,
    TOO_LARGE,
    UNSUPPORTED_MIME,
    ThumbnailFetcher,
    ThumbnailFileStore,
    ThumbnailStorageError,
    ThumbnailStore,
    ThumbnailURLValidationError,
    safe_url_for_storage,
    validate_thumbnail_url,
)
from tests.stage81_helpers import (
    FakeResponse,
    FakeSession,
    UTC_THUMBNAIL_URL,
    UTC_VIDEO_ID,
    db_counts,
    make_header_only_jpeg,
    make_header_only_png,
    make_header_only_webp,
    make_jpeg,
    make_png,
    make_webp,
    seed_video,
    stage8_config,
)

UTC = timezone.utc
VIDEO_ID = UTC_VIDEO_ID
MAXRES_URL = UTC_THUMBNAIL_URL
HQ_URL = f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg"
IMG_URL = f"https://img.youtube.com/vi/{VIDEO_ID}/hqdefault.jpg"


def _session(*routes: tuple[str, object]) -> FakeSession:
    mapping: dict[str, object] = {}
    for url, response in routes:
        mapping[url] = response
    return FakeSession(mapping)


def _image_headers(**extra: str) -> dict[str, str]:
    return {"Content-Type": "image/jpeg", **extra}


def _make_store(database, clock, tmp_path, session, **overrides):
    config = stage8_config(tmp_path, **overrides)
    return ThumbnailStore(
        database,
        config,
        fetcher=ThumbnailFetcher(config, session=session),
        clock=clock,
    )


# ----------------------------------------------------------------- URL safety


def test_url_validation_accepts_only_expected_youtube_hosts_and_paths():
    assert validate_thumbnail_url(f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg") == (
        f"https://i.ytimg.com/vi/{VIDEO_ID}/maxresdefault.jpg"
    )
    assert validate_thumbnail_url(
        f"https://IMG.YOUTUBE.COM/vi/{VIDEO_ID}/hqdefault.jpg?sqp=abc"
    ) == f"https://img.youtube.com/vi/{VIDEO_ID}/hqdefault.jpg?sqp=abc"
    assert "i9.ytimg.com" in ALLOWED_THUMBNAIL_HOSTS
    assert validate_thumbnail_url(
        f"https://i9.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg", expected_video_id=VIDEO_ID
    ).startswith("https://i9.ytimg.com/")

    blocked = [
        f"http://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg",
        f"https://evil.example/vi/{VIDEO_ID}/hqdefault.jpg",
        f"https://i.ytimg.com.evil.example/vi/{VIDEO_ID}/hqdefault.jpg",
        f"https://user:pass@i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg",
        f"https://i.ytimg.com:8443/vi/{VIDEO_ID}/hqdefault.jpg",
        f"https://i.ytimg.com/vi/{VIDEO_ID}/../secret.jpg",
        f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.svg",
        f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg#frag",
        f"https://i.ytimg.com/vi/other0000001/hqdefault.jpg",
        f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg ",
        f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg\n",
        "file:///C:/secret.jpg",
        "https://127.0.0.1/vi/" + VIDEO_ID + "/hqdefault.jpg",
        "",
        None,
        123,
    ]
    for url in blocked:
        with pytest.raises(ThumbnailURLValidationError):
            validate_thumbnail_url(url, expected_video_id=VIDEO_ID)


def test_safe_url_for_storage_removes_credentials_query_and_controls():
    value = safe_url_for_storage(
        "https://user:secret@evil.example/some/path?token=abc#frag"
    )
    assert value == "https://evil.example/some/path"
    assert "secret" not in value and "token" not in value
    assert safe_url_for_storage("not a url") == "<invalid-url>"
    assert safe_url_for_storage("") == "<empty-url>"
    assert len(safe_url_for_storage("https://evil.example/" + "a" * 1000)) <= 512


# ----------------------------------------------------------- image inspection


def test_image_inspection_accepts_jpeg_png_webp_and_reports_dimensions():
    jpeg = inspect_image(
        make_jpeg(1280, 720),
        declared_mime="image/jpeg",
        max_width=8192,
        max_height=8192,
        max_pixels=40_000_000,
    )
    assert (jpeg.image_format, jpeg.extension, jpeg.width, jpeg.height) == (
        "jpeg",
        "jpg",
        1280,
        720,
    )
    png = inspect_image(
        make_png(640, 360),
        declared_mime="image/png; charset=binary",
        max_width=8192,
        max_height=8192,
        max_pixels=40_000_000,
    )
    assert (png.mime_type, png.extension, png.width, png.height) == (
        "image/png",
        "png",
        640,
        360,
    )
    webp = inspect_image(
        make_webp(480, 360),
        declared_mime="image/webp",
        max_width=8192,
        max_height=8192,
        max_pixels=40_000_000,
    )
    assert (webp.mime_type, webp.extension, webp.width, webp.height) == (
        "image/webp",
        "webp",
        480,
        360,
    )
    assert normalize_mime_type(" IMAGE/JPEG ; foo=bar") == "image/jpeg"
    assert normalize_mime_type(None) is None


def test_image_inspection_rejects_mismatch_truncation_unsafe_formats_and_limits():
    common = {"max_width": 8192, "max_height": 8192, "max_pixels": 40_000_000}
    cases = [
        (make_jpeg(100, 100), "image/png"),
        (make_png(100, 100), "image/jpeg"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "image/svg+xml"),
        (b"GIF89a" + b"\x00" * 20, "image/gif"),
        (b"not an image", "image/jpeg"),
        (b"", "image/jpeg"),
        (make_jpeg(100, 100)[:-2], "image/jpeg"),
        (make_png(100, 100)[:24], "image/png"),
        (make_webp(100, 100)[:20], "image/webp"),
    ]
    for data, mime in cases:
        with pytest.raises(ImageInspectionError):
            inspect_image(data, declared_mime=mime, **common)
    with pytest.raises(ImageInspectionError, match="dimensions exceed"):
        inspect_image(
            make_jpeg(9000, 100),
            declared_mime="image/jpeg",
            max_width=8192,
            max_height=8192,
            max_pixels=40_000_000,
        )
    with pytest.raises(ImageInspectionError, match="pixel count"):
        inspect_image(
            make_jpeg(8000, 8000),
            declared_mime="image/jpeg",
            max_width=8192,
            max_height=8192,
            max_pixels=40_000_000,
        )


# ------------------------------------------------------------- file storage


def test_file_store_is_content_addressed_and_never_duplicates_files(tmp_path):
    store = ThumbnailFileStore(tmp_path / "thumbs")
    info = inspect_image(
        make_jpeg(320, 180),
        declared_mime="image/jpeg",
        max_width=8192,
        max_height=8192,
        max_pixels=40_000_000,
    )
    data = make_jpeg(320, 180)
    sha_one, path_one = store.store(data, info)
    sha_two, path_two = store.store(data, info)
    assert sha_one == sha_two == hashlib.sha256(data).hexdigest()
    assert path_one == path_two == f"{sha_one[:2]}/{sha_one[2:4]}/{sha_one}.jpg"
    files = [path for path in (tmp_path / "thumbs").rglob("*") if path.is_file()]
    assert files == [tmp_path / "thumbs" / path_one]
    assert store.read_bytes(path_one) == data
    assert store.exists(path_one) is True

    other_sha, other_path = store.store(make_jpeg(320, 180, extra=b"x"), info)
    assert other_sha != sha_one
    assert other_path != path_one
    assert len([path for path in (tmp_path / "thumbs").rglob("*") if path.is_file()]) == 2

    with pytest.raises(ThumbnailStorageError):
        store.resolve("../../outside.jpg")
    with pytest.raises(ThumbnailStorageError):
        store.resolve(f"{sha_one[:2]}/{sha_one[2:4]}/not-the-digest.jpg")


# ----------------------------------------------------------- fetcher/service


def test_fetch_available_and_bounded_size_headers(tmp_path):
    config = stage8_config(tmp_path, thumbnail_max_bytes=4096)
    body = make_jpeg(320, 180)
    session = _session(
        (
            MAXRES_URL,
            FakeResponse(
                200,
                body,
                {
                    "Content-Type": "image/jpeg; charset=binary",
                    "ETag": '"abc"',
                    "Last-Modified": "Wed, 01 Jan 2026 00:00:00 GMT",
                },
            ),
        )
    )
    fetcher = ThumbnailFetcher(config, session=session)
    result = fetcher.fetch(
        MAXRES_URL,
        expected_video_id=VIDEO_ID,
        etag='"old"',
        last_modified="Tue, 31 Dec 2025 00:00:00 GMT",
    )
    assert result.status == AVAILABLE
    assert result.data == body
    assert (result.mime_type, result.width, result.height) == ("image/jpeg", 320, 180)
    assert result.etag == '"abc"'
    call = session.calls[0]
    assert call["stream"] is True
    assert call["allow_redirects"] is False
    assert call["headers"]["If-None-Match"] == '"old"'
    assert call["headers"]["If-Modified-Since"] == "Tue, 31 Dec 2025 00:00:00 GMT"


def test_fetch_failure_classification_size_mime_and_network(tmp_path):
    config = stage8_config(tmp_path, thumbnail_max_bytes=1024)
    big_jpeg = make_jpeg(320, 180, extra=b"x" * 2000)

    def fetcher_for(response):
        session = _session((MAXRES_URL, response))
        return ThumbnailFetcher(config, session=session), session

    cases = [
        (FakeResponse(404, b"", {}), MISSING, 404),
        (FakeResponse(410, b"", {}), MISSING, 410),
        (FakeResponse(500, b"", {}), HTTP_ERROR, 500),
        (
            FakeResponse(200, make_jpeg(320, 180), {"Content-Type": "text/html"}),
            UNSUPPORTED_MIME,
            200,
        ),
        (
            FakeResponse(200, b"<html>not image</html>", {"Content-Type": "image/jpeg"}),
            INVALID_IMAGE,
            200,
        ),
        (
            FakeResponse(
                200,
                big_jpeg[:100],
                {"Content-Type": "image/jpeg", "Content-Length": str(len(big_jpeg))},
            ),
            TOO_LARGE,
            200,
        ),
        (
            FakeResponse(
                200,
                [big_jpeg[:600], big_jpeg[600:]],
                {"Content-Type": "image/jpeg"},
            ),
            TOO_LARGE,
            200,
        ),
        (
            FakeResponse(
                200, b"", {"Content-Type": "image/jpeg"}, iter_error=requests.ConnectionError("reset")
            ),
            NETWORK_ERROR,
            200,
        ),
    ]
    for response, expected_status, expected_http in cases:
        fetcher, _ = fetcher_for(response)
        result = fetcher.fetch(MAXRES_URL)
        assert result.status == expected_status, (result, expected_status)
        assert result.http_status == expected_http

    fetcher, _ = fetcher_for(requests.ConnectionError("boom"))
    result = fetcher.fetch(MAXRES_URL)
    assert result.status == NETWORK_ERROR
    assert "boom" not in (result.error or "")

    # Missing Content-Type is never accepted, even if bytes look like JPEG.
    session = _session((MAXRES_URL, FakeResponse(200, make_jpeg(320, 180), {})))
    result = ThumbnailFetcher(config, session=session).fetch(MAXRES_URL)
    assert result.status == UNSUPPORTED_MIME


def test_redirects_are_revalidated_against_allowlist(tmp_path):
    config = stage8_config(tmp_path)
    session = FakeSession(
        {
            IMG_URL: FakeResponse(
                301, b"", {"Location": f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg"}
            ),
            HQ_URL: FakeResponse(200, make_jpeg(480, 360), {"Content-Type": "image/jpeg"}),
        }
    )
    result = ThumbnailFetcher(config, session=session).fetch(
        IMG_URL, expected_video_id=VIDEO_ID
    )
    assert result.status == AVAILABLE
    assert result.final_url == HQ_URL
    assert [call["url"] for call in session.calls] == [IMG_URL, HQ_URL]

    blocked_session = FakeSession(
        {IMG_URL: FakeResponse(302, b"", {"Location": "https://evil.example/image.jpg"})}
    )
    blocked = ThumbnailFetcher(config, session=blocked_session).fetch(
        IMG_URL, expected_video_id=VIDEO_ID
    )
    assert blocked.status == BLOCKED_URL
    assert blocked.final_url == "https://evil.example/image.jpg"
    assert len(blocked_session.calls) == 1

    loop_session = FakeSession({IMG_URL: lambda url, kwargs: FakeResponse(302, b"", {"Location": url})})
    looped = ThumbnailFetcher(stage8_config(tmp_path, thumbnail_max_redirects=1), session=loop_session).fetch(
        IMG_URL, expected_video_id=VIDEO_ID
    )
    assert looped.status == HTTP_ERROR
    assert len(loop_session.calls) == 2


def test_store_deduplicates_assets_and_records_changed_content_under_same_url(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    first_bytes = make_jpeg(1280, 720)
    second_bytes = make_jpeg(1280, 720, extra=b"changed")
    responses = [
        FakeResponse(200, first_bytes, {"Content-Type": "image/jpeg", "ETag": '"one"'}),
        FakeResponse(200, first_bytes, {"Content-Type": "image/jpeg", "ETag": '"one"'}),
        FakeResponse(200, second_bytes, {"Content-Type": "image/jpeg", "ETag": '"two"'}),
    ]
    session = FakeSession({MAXRES_URL: responses})
    store = ThumbnailStore(
        database, stage8_config(tmp_path), fetcher=ThumbnailFetcher(stage8_config(tmp_path), session=session), clock=clock
    )

    first = store.observe(VIDEO_ID, MAXRES_URL)
    assert first["status"] == AVAILABLE
    first_sha = hashlib.sha256(first_bytes).hexdigest()
    assert first["asset_sha256"] == first_sha
    assert first["source_url"] == MAXRES_URL
    assert first["observed_at"] == clock.current
    assert first["fetched_at"] == clock.current
    asset = store.get_asset(first_sha)
    assert asset is not None and asset["byte_size"] == len(first_bytes)
    assert Path(tmp_path / "thumbs" / asset["relative_path"]).read_bytes() == first_bytes
    assert db_counts(database, ThumbnailAsset) == 1

    clock.advance(minutes=5)
    second = store.observe(VIDEO_ID, MAXRES_URL)
    assert second["status"] == AVAILABLE
    assert second["asset_sha256"] == first_sha
    # Second request used conditional headers from the first observation.
    assert session.calls[1]["headers"]["If-None-Match"] == '"one"'
    assert db_counts(database, ThumbnailAsset) == 1
    assert db_counts(database, VideoThumbnailObservation) == 2

    clock.advance(minutes=5)
    third = store.observe(VIDEO_ID, MAXRES_URL)
    second_sha = hashlib.sha256(second_bytes).hexdigest()
    assert second_sha != first_sha
    assert third["status"] == AVAILABLE
    assert third["asset_sha256"] == second_sha
    # URL did not change; content did. Both assets and observations remain.
    assert session.calls[2]["url"] == MAXRES_URL
    assert db_counts(database, ThumbnailAsset) == 2
    assert db_counts(database, VideoThumbnailObservation) == 3
    assets = {item["sha256"] for item in store.list_assets()}
    assert assets == {first_sha, second_sha}
    history = store.list_observations(VIDEO_ID)
    assert [item["asset_sha256"] for item in history] == [first_sha, first_sha, second_sha]
    assert all(item["source_url"] == MAXRES_URL for item in history)

    # Same bytes under a different URL reuse the existing asset row/file.
    clock.advance(minutes=5)
    session.routes[HQ_URL] = FakeResponse(
        200, first_bytes, {"Content-Type": "image/jpeg"}
    )
    fourth = store.observe(VIDEO_ID, HQ_URL, variant="high")
    assert fourth["asset_sha256"] == first_sha
    assert db_counts(database, ThumbnailAsset) == 2
    files = [path for path in (tmp_path / "thumbs").rglob("*") if path.is_file()]
    assert len(files) == 2


def test_304_links_previous_asset_without_duplicate_storage(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(640, 360)
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"stable"'}),
                FakeResponse(304, b"", {"ETag": '"stable"'}),
            ]
        }
    )
    config = stage8_config(tmp_path)
    store = ThumbnailStore(
        database, config, fetcher=ThumbnailFetcher(config, session=session), clock=clock
    )
    first = store.observe(VIDEO_ID, MAXRES_URL)
    clock.advance(minutes=10)
    second = store.observe(VIDEO_ID, MAXRES_URL)
    assert second["status"] == NOT_MODIFIED
    assert second["asset_sha256"] == first["asset_sha256"]
    assert second["fetched_at"] == clock.current
    assert second["http_status"] == 304
    assert session.calls[1]["headers"]["If-None-Match"] == '"stable"'
    assert db_counts(database, ThumbnailAsset) == 1
    assert db_counts(database, VideoThumbnailObservation) == 2
    assert len(store.list_assets()) == 1


def test_failures_are_observed_without_assets_or_partial_files(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    config = stage8_config(tmp_path, thumbnail_max_bytes=1024)
    oversized = make_jpeg(320, 180, extra=b"x" * 2000)
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(404, b"", {}),
                FakeResponse(500, b"", {}),
                requests.Timeout("slow"),
                FakeResponse(200, b"<html/>", {"Content-Type": "text/html"}),
                FakeResponse(200, b"not-a-jpeg", {"Content-Type": "image/jpeg"}),
                FakeResponse(200, oversized[:10], {"Content-Type": "image/jpeg", "Content-Length": str(len(oversized))}),
                FakeResponse(200, [oversized[:700], oversized[700:]], {"Content-Type": "image/jpeg"}),
            ]
        }
    )
    store = ThumbnailStore(
        database, config, fetcher=ThumbnailFetcher(config, session=session), clock=clock
    )
    expected = [
        (MISSING, 404),
        (HTTP_ERROR, 500),
        (NETWORK_ERROR, None),
        (UNSUPPORTED_MIME, 200),
        (INVALID_IMAGE, 200),
        (TOO_LARGE, 200),
        (TOO_LARGE, 200),
    ]
    recorded = []
    for _ in expected:
        recorded.append(store.observe(VIDEO_ID, MAXRES_URL))
        clock.advance(seconds=1)
    assert [(item["status"], item["http_status"]) for item in recorded] == expected
    assert all(item["asset_sha256"] is None for item in recorded)
    assert all(item["fetched_at"] is not None for item in recorded)
    assert db_counts(database, ThumbnailAsset) == 0
    assert db_counts(database, VideoThumbnailObservation) == len(expected)
    assert not list((tmp_path / "thumbs").rglob("*.jpg"))
    assert not list((tmp_path / "thumbs").rglob("*.tmp"))


def test_blocked_url_never_touches_network_or_storage(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    session = FakeSession()
    config = stage8_config(tmp_path)
    store = ThumbnailStore(
        database, config, fetcher=ThumbnailFetcher(config, session=session), clock=clock
    )
    observation = store.observe(
        VIDEO_ID, "https://evil.example/vi/other0000001/hqdefault.jpg?token=secret"
    )
    assert observation["status"] == BLOCKED_URL
    assert observation["asset_sha256"] is None
    assert session.calls == []
    assert "token" not in observation["source_url"]
    assert "secret" not in observation["source_url"]
    assert db_counts(database, ThumbnailAsset) == 0
    assert not (tmp_path / "thumbs").exists() or not any(
        path.is_file() for path in (tmp_path / "thumbs").rglob("*")
    )

    # URL for another video is also blocked before any request.
    other_video_url = f"https://i.ytimg.com/vi/other0000001/hqdefault.jpg"
    assert store.observe(VIDEO_ID, other_video_url)["status"] == BLOCKED_URL
    assert session.calls == []


def test_observe_unknown_video_and_observations_as_of(database, clock, tmp_path):
    config = stage8_config(tmp_path)
    session = FakeSession({MAXRES_URL: FakeResponse(404, b"", {})})
    store = ThumbnailStore(
        database, config, fetcher=ThumbnailFetcher(config, session=session), clock=clock
    )
    with pytest.raises(LookupError):
        store.observe(VIDEO_ID, MAXRES_URL)
    with pytest.raises(LookupError):
        store.record_url_observations(VIDEO_ID, {})


def test_observation_history_honours_as_of(database, repository, clock, tmp_path):
    seed_video(repository)
    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    t1 = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    t2 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    first = make_png(100, 100)
    second = make_png(100, 100, extra=b"two")
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(200, first, {"Content-Type": "image/png"}),
                FakeResponse(200, second, {"Content-Type": "image/png"}),
            ]
        }
    )
    config = stage8_config(tmp_path)
    store = ThumbnailStore(
        database, config, fetcher=ThumbnailFetcher(config, session=session), clock=clock
    )
    store.observe(VIDEO_ID, MAXRES_URL, observed_at=t0)
    store.observe(VIDEO_ID, MAXRES_URL, observed_at=t2)
    history = store.list_observations(VIDEO_ID)
    assert len(history) == 2
    as_of_mid = store.list_observations(VIDEO_ID, as_of=t1)
    assert len(as_of_mid) == 1
    assert as_of_mid[0]["asset_sha256"] == hashlib.sha256(first).hexdigest()
    latest_at_mid = store.get_latest_observation(VIDEO_ID, as_of=t1, content_only=True)
    assert latest_at_mid is not None and latest_at_mid["asset_sha256"] == hashlib.sha256(first).hexdigest()
    latest_now = store.get_latest_observation(VIDEO_ID, content_only=True)
    assert latest_now is not None and latest_now["asset_sha256"] == hashlib.sha256(second).hexdigest()

# ---------------------------------------------- full image / bomb validation


def test_real_images_are_fully_decodable_and_pillow_guards_stay_enabled():
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False
    assert Image.MAX_IMAGE_PIXELS is not None and Image.MAX_IMAGE_PIXELS > 0

    for data, mime in (
        (make_jpeg(320, 180), "image/jpeg"),
        (make_png(320, 180), "image/png"),
        (make_webp(320, 180), "image/webp"),
    ):
        info = inspect_image(
            data,
            declared_mime=mime,
            max_width=4096,
            max_height=4096,
            max_pixels=4_000_000,
        )
        assert (info.width, info.height) == (320, 180)
        assert extension_for_format(info.image_format) == info.extension
        # Independent decode proves fixtures are real images, not headers.
        with Image.open(__import__("io").BytesIO(data)) as decoded:
            decoded.load()
            assert decoded.size == (320, 180)

    assert ImageFile.LOAD_TRUNCATED_IMAGES is False
    assert Image.MAX_IMAGE_PIXELS == 89478485


def test_header_only_and_structural_corruption_are_rejected():
    common = dict(max_width=4096, max_height=4096, max_pixels=4_000_000)
    corrupt_png = bytearray(make_png(120, 90))
    idat_index = corrupt_png.find(b"IDAT")
    assert idat_index > 0
    corrupt_png[idat_index + 8] ^= 0xFF  # corrupt compressed payload -> CRC error

    corrupt_jpeg = bytearray(make_jpeg(120, 90))
    # Corrupt bytes inside the scan payload; decoder must reject the data.
    corrupt_jpeg[len(corrupt_jpeg) // 2] ^= 0xFF

    cases = [
        (make_header_only_jpeg(320, 180), "image/jpeg", "jpeg header without scan"),
        (make_header_only_png(320, 180), "image/png", "png without IDAT"),
        (make_header_only_webp(320, 180), "image/webp", "webp without image payload"),
        (bytes(corrupt_png), "image/png", "corrupt PNG chunk"),
        (bytes(corrupt_jpeg), "image/jpeg", "corrupt JPEG scan"),
        (make_jpeg(320, 180)[:-20], "image/jpeg", "truncated JPEG tail"),
        (make_png(320, 180)[: len(make_png(320, 180)) // 2], "image/png", "truncated PNG"),
        (make_webp(320, 180)[: len(make_webp(320, 180)) // 2], "image/webp", "truncated WebP"),
        (make_jpeg(320, 180), "image/png", "actual JPEG declared as PNG"),
        (make_png(320, 180), "image/webp", "actual PNG declared as WebP"),
        (make_webp(320, 180), "image/jpeg", "actual WebP declared as JPEG"),
        (b"\xff\xd8\xff\xd9" + b"garbage" * 10, "image/jpeg", "not an image"),
    ]
    for data, mime, label in cases:
        with pytest.raises(ImageInspectionError):
            inspect_image(data, declared_mime=mime, **common)


def test_dimensions_and_decompression_bombs_are_rejected_before_decode():
    common = dict(max_width=4096, max_height=4096, max_pixels=4_000_000)
    # Header-only huge dimensions (would be a bomb if blindly decoded).
    with pytest.raises(ImageInspectionError):
        inspect_image(make_header_only_png(20_000, 20_000), declared_mime="image/png", **common)
    with pytest.raises(ImageInspectionError):
        inspect_image(make_header_only_jpeg(10_000, 10_000), declared_mime="image/jpeg", **common)
    with pytest.raises(ImageInspectionError):
        inspect_image(make_header_only_webp(16_000, 16_000), declared_mime="image/webp", **common)
    # Real decodable 4.2 MP image: valid data, but above the configured pixel cap.
    with pytest.raises(ImageInspectionError, match="pixel count|dimensions"):
        inspect_image(make_png(2100, 2000), declared_mime="image/png", **common)
    # Wrong/zero dimensions.
    with pytest.raises(ImageInspectionError):
        inspect_image(make_header_only_png(0, 100), declared_mime="image/png", **common)
    with pytest.raises(ImageInspectionError):
        inspect_image(
            make_png(320, 180),
            declared_mime="image/png",
            max_width=100,
            max_height=4096,
            max_pixels=4_000_000,
        )


# --------------------------------------------------------- HTTP 304 integrity


def test_304_without_conditional_headers_is_rejected(database, repository, clock, tmp_path):
    seed_video(repository)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {
            MAXRES_URL: [
                # No ETag / Last-Modified on the first response.
                FakeResponse(200, body, {"Content-Type": "image/jpeg"}),
                FakeResponse(304, b"", {}),
            ]
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    first = store.observe(VIDEO_ID, MAXRES_URL)
    second = store.observe(VIDEO_ID, MAXRES_URL)
    assert first["status"] == AVAILABLE
    assert second["status"] == HTTP_ERROR
    assert second["http_status"] == 304
    assert second["asset_sha256"] is None
    assert second["error"] and "conditional" in second["error"]
    assert session.calls[1]["headers"] == {}
    assert db_counts(database, ThumbnailAsset) == 1
    history = store.list_observations(VIDEO_ID)
    assert [item["status"] for item in history] == [AVAILABLE, HTTP_ERROR]


def test_304_with_missing_asset_file_triggers_unconditional_reload(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'}),
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'}),
            ]
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    first = store.observe(VIDEO_ID, MAXRES_URL)
    asset = store.get_asset(str(first["asset_sha256"]))
    path = tmp_path / "thumbs" / asset["relative_path"]
    path.unlink()  # simulated external loss / crash

    second = store.observe(VIDEO_ID, MAXRES_URL)
    # Previous asset is unusable, so the store must send an unconditional GET
    # (no If-None-Match/If-Modified-Since), even though the old row had ETag.
    assert session.calls[1]["headers"] == {}
    assert second["status"] == AVAILABLE
    assert second["asset_sha256"] == first["asset_sha256"]
    assert path.is_file()
    assert all(item["status"] != NOT_MODIFIED for item in store.list_observations(VIDEO_ID))


def test_304_response_after_missing_file_is_protocol_error_not_not_modified(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'}),
                # Misbehaving server/proxy answers 304 to an unconditional GET.
                FakeResponse(304, b"", {"ETag": '"v1"'}),
            ]
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    first = store.observe(VIDEO_ID, MAXRES_URL)
    asset = store.get_asset(str(first["asset_sha256"]))
    path = tmp_path / "thumbs" / asset["relative_path"]
    path.unlink()

    second = store.observe(VIDEO_ID, MAXRES_URL)
    assert session.calls[1]["headers"] == {}
    assert second["status"] == HTTP_ERROR
    assert second["http_status"] == 304
    assert second["asset_sha256"] is None
    assert all(item["status"] != NOT_MODIFIED for item in store.list_observations(VIDEO_ID))
    # No new asset/observation falsely claims the missing file is still present.
    assert db_counts(database, ThumbnailAsset) == 1
    assert not path.exists()


def test_304_with_corrupted_asset_file_quarantines_and_reloads(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'}),
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"v1"'}),
            ]
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    first = store.observe(VIDEO_ID, MAXRES_URL)
    asset = store.get_asset(str(first["asset_sha256"]))
    path = tmp_path / "thumbs" / asset["relative_path"]
    path.write_bytes(b"corrupted on disk")
    clock.advance(seconds=30)

    second = store.observe(VIDEO_ID, MAXRES_URL)
    assert session.calls[1]["headers"] == {}
    assert second["status"] == AVAILABLE
    assert second["asset_sha256"] == first["asset_sha256"]
    assert path.read_bytes() == body  # restored, not silently left corrupt
    quarantined = list((tmp_path / "thumbs" / ".quarantine").rglob("reason.json"))
    assert len(quarantined) == 1
    import json

    manifest = json.loads(quarantined[0].read_text(encoding="utf-8"))
    assert "integrity" in manifest["reason"]
    assert manifest["original_relative_path"] == asset["relative_path"]
    assert db_counts(database, ThumbnailAsset) == 1
    assert [item["status"] for item in store.list_observations(VIDEO_ID)] == [
        AVAILABLE,
        AVAILABLE,
    ]


def test_304_after_redirect_works_with_same_final_asset_and_validators(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(480, 360)
    session = FakeSession(
        {
            IMG_URL: [
                FakeResponse(301, b"", {"Location": HQ_URL}),
                FakeResponse(301, b"", {"Location": HQ_URL}),
            ],
            HQ_URL: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"redirected"'}),
                FakeResponse(304, b"", {"ETag": '"redirected"'}),
            ],
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    first = store.observe(VIDEO_ID, IMG_URL, variant="high")
    assert first["status"] == AVAILABLE
    assert first["source_url"] == IMG_URL
    assert first["final_url"] == HQ_URL
    asset_sha = first["asset_sha256"]

    clock.advance(seconds=30)
    second = store.observe(VIDEO_ID, IMG_URL, variant="high")
    assert second["status"] == NOT_MODIFIED
    assert second["asset_sha256"] == asset_sha
    assert second["source_url"] == IMG_URL
    assert second["final_url"] == HQ_URL
    # Conditional header was sent on the initial request and forwarded to the
    # allowlisted redirect target.
    assert session.calls[2]["headers"]["If-None-Match"] == '"redirected"'
    assert session.calls[3]["headers"]["If-None-Match"] == '"redirected"'
    assert db_counts(database, ThumbnailAsset) == 1
    assert len(store.list_assets()) == 1


# ----------------------------------------- corruption, reconciliation, faults


def test_file_store_detects_corruption_and_can_quarantine_with_manifest(tmp_path):
    file_store = ThumbnailFileStore(tmp_path / "thumbs")
    body = make_jpeg(320, 180)
    info = inspect_image(
        body,
        declared_mime="image/jpeg",
        max_width=4096,
        max_height=4096,
        max_pixels=4_000_000,
    )
    sha, relative = file_store.store(body, info)
    path = file_store.resolve(relative)
    path.write_bytes(b"corrupt")
    assert file_store.verify(relative, sha) is False
    with pytest.raises(ThumbnailStorageError):
        file_store.store(body, info)  # default: fail closed, never silent overwrite
    assert path.read_bytes() == b"corrupt"

    sha2, relative2 = file_store.store(
        body, info, quarantine_corrupt=True, quarantined_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    assert (sha2, relative2) == (sha, relative)
    assert path.read_bytes() == body
    manifests = list((tmp_path / "thumbs" / ".quarantine").rglob("reason.json"))
    assert len(manifests) == 1
    import json

    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["expected_sha256"] == sha
    assert manifest["reason"]
    quarantined_file = tmp_path / "thumbs" / manifest["quarantined_path"]
    assert quarantined_file.read_bytes() == b"corrupt"


def _age_file(path: Path, when: datetime) -> None:
    import os

    timestamp = when.timestamp()
    os.utime(path, (timestamp, timestamp))


def _insert_orphan_asset(database, file_store, tmp_path, body, created_at):
    info = inspect_image(
        body,
        declared_mime="image/jpeg",
        max_width=4096,
        max_height=4096,
        max_pixels=4_000_000,
    )
    sha, relative = file_store.store(body, info)
    with database.session() as session:
        session.add(
            ThumbnailAsset(
                sha256=sha,
                relative_path=relative,
                byte_size=len(body),
                mime_type=info.mime_type,
                image_format=info.image_format,
                width=info.width,
                height=info.height,
                created_at=created_at,
            )
        )
    return sha, file_store.resolve(relative)


def test_reconcile_reports_and_removes_only_proven_orphans_with_grace_period(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    old_time = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    future = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {MAXRES_URL: FakeResponse(200, body, {"Content-Type": "image/jpeg"})}
    )
    store = _make_store(database, clock, tmp_path, session)
    observed = store.observe(VIDEO_ID, MAXRES_URL, observed_at=old_time)
    referenced_sha = observed["asset_sha256"]

    # Orphan file under canonical layout, old enough to clean.
    orphan_body = make_jpeg(320, 180, extra=b"orphan")
    orphan_sha = hashlib.sha256(orphan_body).hexdigest()
    orphan_rel = f"{orphan_sha[:2]}/{orphan_sha[2:4]}/{orphan_sha}.jpg"
    orphan_path = file_store = store.file_store.resolve(orphan_rel)
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    file_store.write_bytes(orphan_body)
    _age_file(orphan_path, old_time)

    # Orphan .tmp file, old enough to clean.
    tmp_dir = tmp_path / "thumbs" / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path_file = tmp_dir / "abandoned.tmp"
    tmp_path_file.write_bytes(b"partial")
    _age_file(tmp_path_file, old_time)

    # Fresh orphan file: must be preserved by grace period.
    fresh_body = make_jpeg(320, 180, extra=b"fresh-orphan")
    fresh_sha = hashlib.sha256(fresh_body).hexdigest()
    fresh_rel = f"{fresh_sha[:2]}/{fresh_sha[2:4]}/{fresh_sha}.jpg"
    fresh_path = tmp_path / "thumbs" / fresh_rel
    fresh_path.parent.mkdir(parents=True, exist_ok=True)
    fresh_path.write_bytes(fresh_body)
    _age_file(fresh_path, future - timedelta(seconds=10))

    # Asset row without any observation/feature, created long ago.
    orphan_asset_body = make_jpeg(320, 180, extra=b"orphan-asset")
    orphan_asset_sha, orphan_asset_path = _insert_orphan_asset(
        database, store.file_store, tmp_path, orphan_asset_body, old_time
    )
    _age_file(orphan_asset_path, old_time)

    dry = store.reconcile(dry_run=True, min_age_seconds=3600, now=future)
    assert dry["dry_run"] is True
    assert orphan_rel in dry["orphan_files"]
    assert fresh_rel not in dry["orphan_files"]
    assert any(item["sha256"] == orphan_asset_sha for item in dry["orphan_assets"])
    assert dry["tmp_files"] == [".tmp/abandoned.tmp"]
    # Dry run changed nothing.
    assert orphan_path.exists() and tmp_path_file.exists() and orphan_asset_path.exists()
    assert file_store_has_asset(database, orphan_asset_sha)

    applied = store.reconcile(dry_run=False, min_age_seconds=3600, now=future)
    assert applied["dry_run"] is False
    assert not orphan_path.exists()
    assert not tmp_path_file.exists()
    assert not orphan_asset_path.exists()
    assert fresh_path.exists()  # too young: preserved for in-flight writer
    assert not file_store_has_asset(database, orphan_asset_sha)
    # Referenced asset and its observation remain.
    assert store.get_asset(str(referenced_sha)) is not None
    assert store.get_asset(str(referenced_sha))["sha256"] == referenced_sha
    assert db_counts(database, VideoThumbnailObservation) == 1
    assert store.file_store.verify(
        store.get_asset(str(referenced_sha))["relative_path"], str(referenced_sha)
    )


def file_store_has_asset(database, sha256: str) -> bool:
    with database.session() as session:
        return session.get(ThumbnailAsset, sha256) is not None


def test_reconcile_reports_missing_and_corrupt_observations_and_allows_refetch(
    database, repository, clock, tmp_path
):
    video_missing = "vid00000011"
    video_corrupt = "vid00000012"
    seed_video(repository, video_id=video_missing, channel_id="channel00011")
    seed_video(repository, video_id=video_corrupt, channel_id="channel00012")
    url_missing = f"https://i.ytimg.com/vi/{video_missing}/maxresdefault.jpg"
    url_corrupt = f"https://i.ytimg.com/vi/{video_corrupt}/maxresdefault.jpg"
    body_missing = make_jpeg(320, 180, extra=b"missing")
    body_corrupt = make_jpeg(320, 180, extra=b"corrupt")
    session = FakeSession(
        {
            url_missing: [
                FakeResponse(200, body_missing, {"Content-Type": "image/jpeg", "ETag": '"m"'}),
                FakeResponse(200, body_missing, {"Content-Type": "image/jpeg", "ETag": '"m"'}),
            ],
            url_corrupt: [
                FakeResponse(200, body_corrupt, {"Content-Type": "image/jpeg", "ETag": '"c"'}),
                FakeResponse(200, body_corrupt, {"Content-Type": "image/jpeg", "ETag": '"c"'}),
            ],
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    missing_obs = store.observe(video_missing, url_missing)
    corrupt_obs = store.observe(video_corrupt, url_corrupt)
    missing_asset = store.get_asset(str(missing_obs["asset_sha256"]))
    corrupt_asset = store.get_asset(str(corrupt_obs["asset_sha256"]))
    missing_path = tmp_path / "thumbs" / missing_asset["relative_path"]
    corrupt_path = tmp_path / "thumbs" / corrupt_asset["relative_path"]
    missing_path.unlink()
    corrupt_path.write_bytes(b"bitrot")

    report = store.reconcile(dry_run=True, min_age_seconds=0, now=clock.current)
    assert missing_obs["asset_sha256"] in report["missing_asset_files"]
    assert corrupt_obs["asset_sha256"] in report["corrupt_asset_files"]
    affected_ids = {
        item["id"] for item in report["observations_with_missing_or_corrupt_file"]
    }
    assert affected_ids == {missing_obs["id"], corrupt_obs["id"]}
    # Dry-run does not touch the corrupt file or history.
    assert corrupt_path.read_bytes() == b"bitrot"
    assert db_counts(database, VideoThumbnailObservation) == 2

    applied = store.reconcile(
        dry_run=False, min_age_seconds=0, quarantine_corrupt=True, now=clock.current
    )
    assert len(applied["quarantined_files"]) == 1
    assert not corrupt_path.exists()
    assert missing_path.exists() is False
    # Immutable history is not deleted by reconciliation.
    assert db_counts(database, VideoThumbnailObservation) == 2

    # Refetch restores both assets; prior unusable files force unconditional GETs.
    clock.advance(seconds=60)
    restored_missing = store.observe(video_missing, url_missing)
    restored_corrupt = store.observe(video_corrupt, url_corrupt)
    assert restored_missing["status"] == AVAILABLE
    assert restored_missing["asset_sha256"] == missing_obs["asset_sha256"]
    assert restored_corrupt["status"] == AVAILABLE
    assert restored_corrupt["asset_sha256"] == corrupt_obs["asset_sha256"]
    assert missing_path.read_bytes() == body_missing
    assert corrupt_path.read_bytes() == body_corrupt
    assert session.calls[2]["headers"] == {}
    assert session.calls[3]["headers"] == {}


def test_fault_after_file_write_before_db_commit_is_recoverable_and_idempotent(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg"}),
                FakeResponse(200, body, {"Content-Type": "image/jpeg"}),
                FakeResponse(200, body, {"Content-Type": "image/jpeg"}),
            ]
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TRIGGER fail_observation_insert "
                "BEFORE INSERT ON video_thumbnail_observations "
                "BEGIN SELECT RAISE(ABORT, 'forced observation failure'); END"
            )
        )
    with pytest.raises(DatabaseError):
        store.observe(VIDEO_ID, MAXRES_URL, observed_at=datetime(2026, 1, 1, 10, 0, tzinfo=UTC))

    # File is an inert orphan; both DB rows were rolled back atomically.
    files = [path for path in (tmp_path / "thumbs").rglob("*") if path.is_file()]
    assert len(files) == 1
    assert not any(path.suffix == ".tmp" for path in files)
    assert db_counts(database, ThumbnailAsset) == 0
    assert db_counts(database, VideoThumbnailObservation) == 0

    with database.engine.begin() as connection:
        connection.execute(text("DROP TRIGGER fail_observation_insert"))

    # Retry is idempotent: same content-addressed file is reused, no duplicate.
    clock.set(datetime(2026, 1, 1, 11, 0, tzinfo=UTC))
    retried = store.observe(VIDEO_ID, MAXRES_URL)
    assert retried["status"] == AVAILABLE
    files = [path for path in (tmp_path / "thumbs").rglob("*") if path.is_file()]
    assert len(files) == 1
    assert db_counts(database, ThumbnailAsset) == 1
    assert db_counts(database, VideoThumbnailObservation) == 1
    report = store.reconcile(dry_run=True, min_age_seconds=0, now=datetime(2026, 1, 2, tzinfo=UTC))
    assert report["orphan_files"] == []
    assert report["orphan_assets"] == []


def test_fault_then_reconcile_removes_orphan_and_retry_recreates_it(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {MAXRES_URL: FakeResponse(200, body, {"Content-Type": "image/jpeg"})}
    )
    store = _make_store(database, clock, tmp_path, session)
    with database.engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TRIGGER fail_observation_insert2 "
                "BEFORE INSERT ON video_thumbnail_observations "
                "BEGIN SELECT RAISE(ABORT, 'forced observation failure'); END"
            )
        )
    with pytest.raises(DatabaseError):
        store.observe(VIDEO_ID, MAXRES_URL, observed_at=datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    with database.engine.begin() as connection:
        connection.execute(text("DROP TRIGGER fail_observation_insert2"))

    report = store.reconcile(
        dry_run=False,
        min_age_seconds=0,
        now=datetime(2027, 1, 1, tzinfo=UTC),
    )
    assert len(report["orphan_files"]) == 1
    assert report["removed_files"] == report["orphan_files"]
    assert db_counts(database, ThumbnailAsset) == 0
    assert db_counts(database, VideoThumbnailObservation) == 0

    clock.set(datetime(2026, 1, 1, 11, 0, tzinfo=UTC))
    retried = store.observe(VIDEO_ID, MAXRES_URL)
    assert retried["status"] == AVAILABLE
    assert db_counts(database, ThumbnailAsset) == 1
    assert db_counts(database, VideoThumbnailObservation) == 1


def test_fault_during_file_write_leaves_no_db_rows_or_partial_files(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {MAXRES_URL: FakeResponse(200, body, {"Content-Type": "image/jpeg"})}
    )
    store = _make_store(database, clock, tmp_path, session)

    def fail_write(data, info, **kwargs):
        raise OSError("simulated disk full")

    store.file_store.store = fail_write  # type: ignore[method-assign]
    with pytest.raises(OSError, match="disk full"):
        store.observe(VIDEO_ID, MAXRES_URL)
    assert db_counts(database, ThumbnailAsset) == 0
    assert db_counts(database, VideoThumbnailObservation) == 0
    assert not list((tmp_path / "thumbs").rglob("*"))


# ---------------------------------------- backdated observation ordering


def test_backdated_observation_does_not_use_future_prior_state(
    database, repository, clock, tmp_path
):
    seed_video(repository)
    later = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    earlier = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    body = make_jpeg(320, 180)
    session = FakeSession(
        {
            MAXRES_URL: [
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"later"'}),
                FakeResponse(200, body, {"Content-Type": "image/jpeg", "ETag": '"earlier"'}),
            ]
        }
    )
    store = _make_store(database, clock, tmp_path, session)
    first = store.observe(VIDEO_ID, MAXRES_URL, observed_at=later)
    # Backdated operation must NOT see the chronologically future observation
    # as its prior state (no conditional headers, no not_modified).
    second = store.observe(VIDEO_ID, MAXRES_URL, observed_at=earlier)
    assert first["status"] == AVAILABLE and second["status"] == AVAILABLE
    assert session.calls[1]["headers"] == {}
    history = store.list_observations(VIDEO_ID)
    assert [item["observed_at"] for item in history] == [earlier, later]
    assert all(item["status"] == AVAILABLE for item in history)
