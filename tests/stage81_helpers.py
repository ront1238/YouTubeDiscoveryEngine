from __future__ import annotations

import hashlib
import struct
import zlib
from io import BytesIO
from pathlib import Path

from PIL import Image

from discovery.collector import SearchPage
from discovery.database import Repository, VideoData, VideoStats
from discovery.patterns.config import Stage8Config
from tests.fakes import FakeClient

UTC_VIDEO_ID = "vid00000001"
UTC_THUMBNAIL_URL = f"https://i.ytimg.com/vi/{UTC_VIDEO_ID}/maxresdefault.jpg"


def _color_for(extra: bytes) -> tuple[int, int, int]:
    digest = hashlib.sha256(extra or b"default").digest()
    return digest[0], digest[1], digest[2]


def _real_image(
    width: int,
    height: int,
    *,
    extra: bytes,
    pil_format: str,
    save_options: dict[str, object] | None = None,
) -> bytes:
    """Generate a genuinely decodable image with deterministic varying pixels."""

    image = Image.new("RGB", (width, height), _color_for(extra))
    # Add a contrasting band so JPEG/WebP differences are real pixel changes.
    if width >= 4 and height >= 4:
        image.putpixel((width // 2, height // 2), (255, 255, 255))
    buffer = BytesIO()
    image.save(buffer, format=pil_format, **(save_options or {}))
    return buffer.getvalue()


def make_jpeg(width: int, height: int, *, extra: bytes = b"") -> bytes:
    return _real_image(width, height, extra=extra, pil_format="JPEG", save_options={"quality": 85})


def make_png(width: int, height: int, *, extra: bytes = b"") -> bytes:
    return _real_image(width, height, extra=extra, pil_format="PNG")


def make_webp(width: int, height: int, *, extra: bytes = b"") -> bytes:
    return _real_image(width, height, extra=extra, pil_format="WEBP", save_options={"lossless": True})


def make_header_only_jpeg(width: int = 320, height: int = 180) -> bytes:
    """SOI + APP0 + SOF0 + EOI without SOS/scan data (must be rejected)."""

    app0_payload = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    app0 = b"\xff\xe0" + struct.pack(">H", len(app0_payload) + 2) + app0_payload
    sof_payload = b"\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"
    sof = b"\xff\xc0" + struct.pack(">H", len(sof_payload) + 2) + sof_payload
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def make_header_only_png(width: int = 320, height: int = 180) -> bytes:
    """PNG signature + IHDR + IEND without IDAT image data (must be rejected)."""

    payload = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    chunk_type = b"IHDR"
    crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + chunk_type + payload + struct.pack(">I", crc)
    iend = b"\x00\x00\x00\x00IEND\xaeB`\x82"
    return b"\x89PNG\r\n\x1a\n" + ihdr + iend


def make_header_only_webp(width: int = 320, height: int = 180) -> bytes:
    """RIFF/WebP VP8X header only, without VP8/VP8L image payload."""

    chunk_payload = (
        b"\x00\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    body = b"WEBP" + b"VP8X" + struct.pack("<I", len(chunk_payload)) + chunk_payload
    return b"RIFF" + struct.pack("<I", len(body)) + body


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        body: bytes | list[bytes] = b"",
        headers: dict[str, str] | None = None,
        *,
        iter_error: BaseException | None = None,
    ) -> None:
        self.status_code = status_code
        self._chunks = list(body) if isinstance(body, list) else [body]
        self.headers = headers or {}
        self.iter_error = iter_error
        self.closed = False

    def iter_content(self, chunk_size: int = 65536):
        for chunk in self._chunks:
            if chunk:
                yield chunk
        if self.iter_error is not None:
            raise self.iter_error

    def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, routes: dict[str, object] | None = None) -> None:
        self.routes = dict(routes or {})
        self.calls: list[dict[str, object]] = []

    def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        route = self.routes.get(url)
        if isinstance(route, list):
            route = route.pop(0) if route else None
        if route is None:
            return FakeResponse(404)
        if isinstance(route, BaseException):
            raise route
        if callable(route):
            route = route(url, kwargs)
        if isinstance(route, BaseException):
            raise route
        return route

    def close(self) -> None:
        return None


def stage8_config(tmp_path: Path, **overrides: object) -> Stage8Config:
    values: dict[str, object] = {
        "_env_file": None,
        "thumbnail_storage_dir": tmp_path / "thumbs",
        "thumbnail_max_bytes": 64 * 1024,
        "thumbnail_timeout_seconds": 3.0,
    }
    values.update(overrides)
    return Stage8Config(**values)


def seed_video(
    repository: Repository,
    *,
    video_id: str = UTC_VIDEO_ID,
    channel_id: str = "channel00001",
    title: str = "Seed video",
    description: str | None = None,
    topic_categories: tuple[str, ...] | None = None,
    thumbnail_urls: dict[str, dict[str, object]] | None = None,
    stats: VideoStats | None = None,
) -> int:
    run_id = repository.start_run("seed_stage8")
    repository.upsert_video(
        VideoData(
            video_id=video_id,
            channel_id=channel_id,
            channel_title="Seed channel",
            title=title,
            description=description,
            published_at=repository.now(),
            duration="PT1M",
            duration_seconds=60,
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            stats=stats or VideoStats(100, 10, 1),
            format="short_candidate",
            format_is_estimate=True,
            topic_categories=topic_categories,
            thumbnail_urls=thumbnail_urls,
        ),
        run_id=run_id,
    )
    repository.finish_run(run_id)
    return run_id


def collector_video_payload(
    video_id: str,
    channel_id: str,
    *,
    title: str = "Collected video",
    description: str | None = "Collected description",
    topic_categories: tuple[str, ...] | None = (
        "https://en.wikipedia.org/wiki/Technology",
    ),
    thumbnails: dict[str, dict[str, object]] | None = None,
) -> dict:
    snippet: dict[str, object] = {
        "channelId": channel_id,
        "channelTitle": f"Channel {channel_id}",
        "title": title,
        "publishedAt": "2025-12-31T10:00:00Z",
        "categoryId": "27",
    }
    if description is not None:
        snippet["description"] = description
    if thumbnails is not None:
        snippet["thumbnails"] = thumbnails
    payload: dict[str, object] = {
        "id": video_id,
        "snippet": snippet,
        "contentDetails": {"duration": "PT1M", "definition": "hd", "caption": "false"},
        "statistics": {"viewCount": "1000", "likeCount": "10", "commentCount": "1"},
    }
    if topic_categories is not None:
        payload["topicDetails"] = {"topicCategories": list(topic_categories)}
    return payload


def sample_thumbnails(video_id: str = UTC_VIDEO_ID) -> dict[str, dict[str, object]]:
    return {
        "default": {
            "url": f"https://i.ytimg.com/vi/{video_id}/default.jpg",
            "width": 120,
            "height": 90,
        },
        "high": {
            "url": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "width": 480,
            "height": 360,
        },
        "maxres": {
            "url": f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
            "width": 1280,
            "height": 720,
        },
    }


def seed_collector_query(repository: Repository) -> int:
    for query in repository.list_search_queries():
        repository.delete_search_query(query["id"])
    return repository.create_search_query("stage8 query")


def fake_collector(
    video: dict,
    *,
    channel_id: str = "channel00001",
    channel_title: str = "Channel channel00001",
) -> FakeClient:
    video_id = video["id"]
    return FakeClient(
        search_pages={
            "stage8 query": [
                SearchPage(
                    items=[{"id": {"kind": "youtube#video", "videoId": video_id}}],
                    next_page_token=None,
                )
            ]
        },
        videos={video_id: video},
        channels={
            channel_id: {
                "id": channel_id,
                "snippet": {"title": channel_title},
                "statistics": {"subscriberCount": "100", "viewCount": "1000", "videoCount": "2"},
            }
        },
    )


def db_counts(db, model) -> int:
    from sqlalchemy import func, select

    with db.session() as session:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)


__all__ = [
    "FakeResponse",
    "FakeSession",
    "UTC_THUMBNAIL_URL",
    "UTC_VIDEO_ID",
    "collector_video_payload",
    "db_counts",
    "fake_collector",
    "make_header_only_jpeg",
    "make_header_only_png",
    "make_header_only_webp",
    "make_jpeg",
    "make_png",
    "make_webp",
    "sample_thumbnails",
    "seed_collector_query",
    "seed_video",
    "stage8_config",
]
