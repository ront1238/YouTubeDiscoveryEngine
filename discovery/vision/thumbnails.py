"""Local content-addressed thumbnail storage and safe fetching.

The Collector only records thumbnail URL metadata (no image download here).
Actual image downloads are isolated in :class:`ThumbnailFetcher` and must use
the YouTube thumbnail host allowlist, HTTPS, bounded size and image signature
validation. Binary files live under ``Stage8Config.thumbnail_storage_dir``;
SQLite stores only metadata, observations and SHA-256 references.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from discovery.database.models import (
    CollectionRun,
    ThumbnailAsset,
    Video,
    VideoFeatureRecord,
    VideoThumbnailObservation,
)
from discovery.patterns.config import Stage8Config
from discovery.timeutils import to_utc, utc_now
from discovery.vision.images import (
    ALLOWED_IMAGE_MIME_TYPES,
    ImageInfo,
    ImageInspectionError,
    inspect_image,
    normalize_mime_type,
)

ALLOWED_THUMBNAIL_HOSTS = frozenset(
    {
        "i.ytimg.com",
        "img.youtube.com",
        "i1.ytimg.com",
        "i2.ytimg.com",
        "i3.ytimg.com",
        "i4.ytimg.com",
        "i5.ytimg.com",
        "i6.ytimg.com",
        "i7.ytimg.com",
        "i8.ytimg.com",
        "i9.ytimg.com",
    }
)
_THUMBNAIL_PATH_RE = re.compile(
    r"^/(?:vi|vi_webp|an_webp|vi_live)/(?P<video_id>[A-Za-z0-9_-]{6,64})/"
    r"[A-Za-z0-9_]{1,64}\.(?:jpg|jpeg|png|webp)$",
    re.IGNORECASE,
)
_VARIANT_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_URL_VARIANT_KEYS = frozenset({"default", "medium", "high", "standard", "maxres"})

URL_OBSERVED = "url_observed"
AVAILABLE = "available"
NOT_MODIFIED = "not_modified"
MISSING = "missing"
BLOCKED_URL = "blocked_url"
TOO_LARGE = "too_large"
UNSUPPORTED_MIME = "unsupported_mime"
INVALID_IMAGE = "invalid_image"
NETWORK_ERROR = "network_error"
HTTP_ERROR = "http_error"
THUMBNAIL_STATUSES = (
    URL_OBSERVED,
    AVAILABLE,
    NOT_MODIFIED,
    MISSING,
    BLOCKED_URL,
    TOO_LARGE,
    UNSUPPORTED_MIME,
    INVALID_IMAGE,
    NETWORK_ERROR,
    HTTP_ERROR,
)
_FAILURE_STATUSES = frozenset(
    {MISSING, BLOCKED_URL, TOO_LARGE, UNSUPPORTED_MIME, INVALID_IMAGE, NETWORK_ERROR, HTTP_ERROR}
)


class ThumbnailURLValidationError(ValueError):
    """Thumbnail URL is not an allowed YouTube thumbnail URL."""


class ThumbnailStorageError(RuntimeError):
    """Local content-addressed file storage is inconsistent."""


@dataclass(frozen=True, slots=True)
class FetchResult:
    status: str
    http_status: int | None = None
    final_url: str | None = None
    data: bytes | None = None
    mime_type: str | None = None
    image_format: str | None = None
    width: int | None = None
    height: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    error: str | None = None


def validate_thumbnail_url(url: object, *, expected_video_id: str | None = None) -> str:
    """Validate and canonicalize a YouTube thumbnail URL.

    Only HTTPS URLs on the expected YouTube image hosts with a ``/vi/...``
    thumbnail path are accepted. Userinfo, non-default ports, fragments,
    control characters and lookalike suffixes are rejected.
    """

    if not isinstance(url, str):
        raise ThumbnailURLValidationError("thumbnail URL must be a string")
    if url != url.strip():
        raise ThumbnailURLValidationError("thumbnail URL must not have surrounding whitespace")
    raw = url
    if not raw:
        raise ThumbnailURLValidationError("thumbnail URL is empty")
    if len(raw) > 2048:
        raise ThumbnailURLValidationError("thumbnail URL is too long")
    if any(character.isspace() or ord(character) < 32 for character in raw):
        raise ThumbnailURLValidationError("thumbnail URL contains whitespace/control characters")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ThumbnailURLValidationError("thumbnail URL is malformed") from exc
    if parsed.scheme.lower() != "https":
        raise ThumbnailURLValidationError("thumbnail URL must use https")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_THUMBNAIL_HOSTS:
        raise ThumbnailURLValidationError("thumbnail host is not an allowed YouTube host")
    if host.endswith("."):
        raise ThumbnailURLValidationError("thumbnail host must not end with a dot")
    if parsed.username is not None or parsed.password is not None:
        raise ThumbnailURLValidationError("thumbnail URL must not contain credentials")
    if port is not None:
        raise ThumbnailURLValidationError("thumbnail URL must not specify a custom port")
    if parsed.netloc.lower() != host:
        raise ThumbnailURLValidationError("thumbnail URL authority is not canonical")
    if parsed.fragment:
        raise ThumbnailURLValidationError("thumbnail URL must not contain a fragment")
    if "\\" in parsed.path:
        raise ThumbnailURLValidationError("thumbnail URL path is invalid")
    match = _THUMBNAIL_PATH_RE.match(parsed.path)
    if match is None:
        raise ThumbnailURLValidationError("thumbnail URL path is not a supported YouTube thumbnail path")
    if expected_video_id is not None and match.group("video_id") != expected_video_id:
        raise ThumbnailURLValidationError("thumbnail URL belongs to another video")
    return urlunsplit(("https", host, parsed.path, parsed.query, ""))


def safe_url_for_storage(url: object) -> str:
    """Return a bounded, credential-free representation for rejected URLs."""

    raw = str(url or "").strip()
    if not raw:
        return "<empty-url>"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "<invalid-url>"
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return "<invalid-url>"
    host = parsed.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    cleaned = urlunsplit((parsed.scheme.lower(), host, parsed.path, "", ""))
    return cleaned[:512]


def _header(headers: object, name: str) -> str | None:
    target = name.lower()
    if isinstance(headers, Mapping):
        for key, value in headers.items():
            if str(key).lower() == target and value is not None:
                return str(value)
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name)
        return str(value) if value is not None else None
    return None


def _close_response(response: object) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync after rename (no-op where unsupported)."""

    try:
        descriptor = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


class _TooLarge(Exception):
    pass


def _read_limited(response: object, max_bytes: int) -> bytes:
    iterator = getattr(response, "iter_content", None)
    if not callable(iterator):
        raise OSError("response does not support streaming")
    chunks: list[bytes] = []
    total = 0
    for chunk in iterator(chunk_size=65536):
        if not isinstance(chunk, (bytes, bytearray)):
            raise OSError("response stream returned non-bytes")
        total += len(chunk)
        if total > max_bytes:
            raise _TooLarge()
        chunks.append(bytes(chunk))
    return b"".join(chunks)


class ThumbnailFileStore:
    """Content-addressed filesystem storage: ``root/aa/bb/<sha256>.<ext>``."""

    _CANONICAL_RE = re.compile(
        r"[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{64}\.(?:jpg|png|webp)"
    )
    _INTERNAL_DIRS = frozenset({".tmp", ".quarantine"})

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize filesystem mutations with SQLite metadata commits.

        The lock is advisory and cross-process (msvcrt on Windows, flock on
        POSIX). It prevents reconcile() from removing a content-addressed file
        between observe() verifying/writing it and committing its DB rows.
        """

        self.root.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.root.parent / f".{self.root.name}.lock"
        descriptor = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                deadline = time.monotonic() + 30.0
                while True:
                    try:
                        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise ThumbnailStorageError(
                                "timed out waiting for thumbnail storage lock"
                            )
                        time.sleep(0.02)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(descriptor, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass

    def relative_path_for(self, sha256: str, extension: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("invalid SHA-256 digest")
        if extension not in {"jpg", "png", "webp"}:
            raise ValueError("unsupported image extension")
        return f"{sha256[:2]}/{sha256[2:4]}/{sha256}.{extension}"

    def resolve(self, relative_path: str) -> Path:
        if not isinstance(relative_path, str) or not self._CANONICAL_RE.fullmatch(
            relative_path
        ):
            raise ThumbnailStorageError("asset path is not a canonical content-addressed path")
        candidate = (self.root / relative_path).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ThumbnailStorageError("asset path escapes storage root") from exc
        return candidate

    def verify(self, relative_path: str, expected_sha256: str) -> bool:
        """Return True only when the canonical file exists and matches SHA-256."""

        if not isinstance(expected_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_sha256
        ):
            return False
        try:
            candidate = self.resolve(relative_path)
        except ThumbnailStorageError:
            return False
        if not candidate.is_file():
            return False
        try:
            digest = hashlib.sha256()
            with candidate.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
        except OSError:
            return False
        return digest.hexdigest() == expected_sha256

    def quarantine(
        self,
        relative_path: str,
        *,
        reason: str,
        quarantined_at: datetime | None = None,
    ) -> str:
        """Move a corrupt/unusable asset into ``.quarantine`` without deleting it.

        A reason manifest is written next to the isolated file. The canonical
        path becomes free for a later verified replacement; nothing is
        overwritten silently.
        """

        source = self.resolve(relative_path)
        if not source.is_file():
            raise FileNotFoundError(f"asset file does not exist: {relative_path}")
        timestamp = (
            to_utc(quarantined_at) if quarantined_at is not None else utc_now()
        )
        stamp = timestamp.strftime("%Y%m%dT%H%M%S%fZ")
        slot = f"{stamp}_{uuid.uuid4().hex[:8]}"
        quarantine_root = self.root / ".quarantine" / slot
        target = quarantine_root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        original_size = source.stat().st_size
        os.replace(source, target)
        _fsync_directory(target.parent)
        _fsync_directory(source.parent)
        manifest = {
            "original_relative_path": relative_path,
            "expected_sha256": Path(relative_path).stem,
            "quarantined_at": timestamp.isoformat(),
            "reason": str(reason)[:1000],
            "observed_byte_size": int(original_size),
            "quarantined_path": target.relative_to(self.root).as_posix(),
        }
        manifest_path = quarantine_root / "reason.json"
        with manifest_path.open("w", encoding="utf-8") as handle:
            json.dump(manifest, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_directory(quarantine_root)
        return target.relative_to(self.root).as_posix()

    def _write_new_file(self, payload: bytes, sha256: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_dir = self.root / ".tmp"
        temporary_dir.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f"{sha256}.", suffix=".tmp", dir=str(temporary_dir)
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, destination)
            _fsync_directory(destination.parent)
        except BaseException:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def store(
        self,
        data: bytes,
        info: ImageInfo,
        *,
        quarantine_corrupt: bool = False,
        quarantined_at: datetime | None = None,
    ) -> tuple[str, str]:
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValueError("image data must be non-empty bytes")
        payload = bytes(data)
        sha256 = hashlib.sha256(payload).hexdigest()
        relative_path = self.relative_path_for(sha256, info.extension)
        destination = self.resolve(relative_path)
        if destination.exists():
            if self.verify(relative_path, sha256):
                return sha256, relative_path
            if not quarantine_corrupt:
                raise ThumbnailStorageError(
                    "existing content-addressed thumbnail file is corrupted"
                )
            # Isolate, never overwrite silently. If a concurrent writer already
            # moved/replaced the bad file, re-check before writing.
            try:
                self.quarantine(
                    relative_path,
                    reason="existing file failed SHA-256 integrity verification",
                    quarantined_at=quarantined_at,
                )
            except FileNotFoundError:
                pass
            if destination.exists() and self.verify(relative_path, sha256):
                return sha256, relative_path
        self._write_new_file(payload, sha256, destination)
        return sha256, relative_path

    def read_bytes(self, relative_path: str) -> bytes:
        return self.resolve(relative_path).read_bytes()

    def exists(self, relative_path: str) -> bool:
        return self.resolve(relative_path).is_file()


class ThumbnailFetcher:
    """Bounded, host-restricted HTTP fetcher for YouTube thumbnail images.

    No redirects are followed implicitly: every redirect target is revalidated
    against the allowlist. Only streaming responses are read, with a hard byte
    limit enforced independently of Content-Length.
    """

    def __init__(
        self,
        config: Stage8Config,
        *,
        session: object | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.config = config
        self._session = session
        self._owns_session = session is None
        self._clock = clock

    def _get_session(self) -> object:
        if self._session is None:
            self._session = requests.Session()
        return self._session

    def close(self) -> None:
        if self._owns_session and self._session is not None:
            close = getattr(self._session, "close", None)
            if callable(close):
                close()
        self._session = None

    def fetch(
        self,
        url: object,
        *,
        expected_video_id: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        known_asset_sha256: str | None = None,
    ) -> FetchResult:
        try:
            current_url = validate_thumbnail_url(
                url, expected_video_id=expected_video_id
            )
        except ThumbnailURLValidationError as exc:
            return FetchResult(
                status=BLOCKED_URL,
                final_url=safe_url_for_storage(url),
                error=str(exc)[:500],
            )

        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = str(etag)[:256]
        if last_modified:
            headers["If-Modified-Since"] = str(last_modified)[:128]

        conditional_sent = bool(headers)
        session = self._get_session()
        redirects = 0
        while True:
            response: object | None = None
            try:
                try:
                    response = session.get(  # type: ignore[attr-defined]
                        current_url,
                        headers=headers,
                        timeout=self.config.thumbnail_timeout_seconds,
                        stream=True,
                        allow_redirects=False,
                    )
                except (requests.RequestException, OSError) as exc:
                    return FetchResult(
                        status=NETWORK_ERROR,
                        final_url=current_url,
                        error=f"network error: {type(exc).__name__}",
                    )
                status = int(getattr(response, "status_code", 0) or 0)
                response_headers = getattr(response, "headers", {})
                if status in {301, 302, 303, 307, 308}:
                    if redirects >= self.config.thumbnail_max_redirects:
                        return FetchResult(
                            status=HTTP_ERROR,
                            http_status=status,
                            final_url=current_url,
                            error="too many redirects",
                        )
                    location = _header(response_headers, "Location")
                    if not location:
                        return FetchResult(
                            status=HTTP_ERROR,
                            http_status=status,
                            final_url=current_url,
                            error="redirect without Location",
                        )
                    try:
                        next_url = validate_thumbnail_url(
                            urljoin(current_url, location),
                            expected_video_id=expected_video_id,
                        )
                    except ThumbnailURLValidationError as exc:
                        return FetchResult(
                            status=BLOCKED_URL,
                            http_status=status,
                            final_url=safe_url_for_storage(location),
                            error="blocked redirect: " + str(exc)[:400],
                        )
                    current_url = next_url
                    redirects += 1
                    continue
                if status == 304:
                    if known_asset_sha256 and conditional_sent:
                        return FetchResult(
                            status=NOT_MODIFIED,
                            http_status=304,
                            final_url=current_url,
                            etag=_header(response_headers, "ETag") or etag,
                            last_modified=_header(response_headers, "Last-Modified")
                            or last_modified,
                        )
                    return FetchResult(
                        status=HTTP_ERROR,
                        http_status=304,
                        final_url=current_url,
                        error=(
                            "HTTP 304 without a previously stored asset"
                            if not known_asset_sha256
                            else "HTTP 304 received without conditional request headers"
                        ),
                    )
                if status in {404, 410}:
                    return FetchResult(
                        status=MISSING,
                        http_status=status,
                        final_url=current_url,
                        error=f"HTTP {status}",
                    )
                if status != 200:
                    return FetchResult(
                        status=HTTP_ERROR,
                        http_status=status,
                        final_url=current_url,
                        error=f"HTTP {status}",
                    )
                declared_mime = normalize_mime_type(
                    _header(response_headers, "Content-Type")
                )
                if declared_mime not in ALLOWED_IMAGE_MIME_TYPES:
                    return FetchResult(
                        status=UNSUPPORTED_MIME,
                        http_status=status,
                        final_url=current_url,
                        error="unsupported or missing Content-Type",
                    )
                raw_length = _header(response_headers, "Content-Length")
                if raw_length is not None:
                    try:
                        if int(raw_length) > self.config.thumbnail_max_bytes:
                            return FetchResult(
                                status=TOO_LARGE,
                                http_status=status,
                                final_url=current_url,
                                error="Content-Length exceeds configured maximum",
                            )
                    except ValueError:
                        pass
                try:
                    data = _read_limited(response, self.config.thumbnail_max_bytes)
                except _TooLarge:
                    return FetchResult(
                        status=TOO_LARGE,
                        http_status=status,
                        final_url=current_url,
                        error="response body exceeds configured maximum",
                    )
                except (requests.RequestException, OSError) as exc:
                    return FetchResult(
                        status=NETWORK_ERROR,
                        http_status=status,
                        final_url=current_url,
                        error=f"network read error: {type(exc).__name__}",
                    )
                if not data:
                    return FetchResult(
                        status=INVALID_IMAGE,
                        http_status=status,
                        final_url=current_url,
                        error="empty image payload",
                    )
                try:
                    info = inspect_image(
                        data,
                        declared_mime=declared_mime,
                        max_width=self.config.thumbnail_max_width,
                        max_height=self.config.thumbnail_max_height,
                        max_pixels=self.config.thumbnail_max_pixels,
                    )
                except ImageInspectionError as exc:
                    return FetchResult(
                        status=INVALID_IMAGE,
                        http_status=status,
                        final_url=current_url,
                        error=str(exc)[:500],
                    )
                return FetchResult(
                    status=AVAILABLE,
                    http_status=status,
                    final_url=current_url,
                    data=data,
                    mime_type=info.mime_type,
                    image_format=info.image_format,
                    width=info.width,
                    height=info.height,
                    etag=_header(response_headers, "ETag"),
                    last_modified=_header(response_headers, "Last-Modified"),
                )
            finally:
                if response is not None:
                    _close_response(response)


def normalize_thumbnail_metadata(
    thumbnails: object,
) -> dict[str, dict[str, object]]:
    """Normalize YouTube ``snippet.thumbnails`` into variant -> {url,width,height}."""

    if not isinstance(thumbnails, Mapping):
        return {}
    normalized: dict[str, dict[str, object]] = {}
    for raw_variant, raw_entry in thumbnails.items():
        if not isinstance(raw_variant, str) or not isinstance(raw_entry, Mapping):
            continue
        variant = raw_variant.strip().lower()
        if not _VARIANT_RE.fullmatch(variant):
            continue
        url = raw_entry.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        url = url.strip()
        if len(url) > 4096:
            continue
        width = raw_entry.get("width")
        height = raw_entry.get("height")
        width = width if isinstance(width, int) and not isinstance(width, bool) and width > 0 else None
        height = height if isinstance(height, int) and not isinstance(height, bool) and height > 0 else None
        normalized[variant] = {"url": url, "width": width, "height": height}
    return normalized


def record_thumbnail_metadata(
    session: Session,
    *,
    video_id: str,
    thumbnails: object,
    observed_at: datetime,
    run_id: int | None = None,
) -> int:
    """Append URL-metadata observations only for changed/added variants.

    This function never deletes or overwrites prior observations and never
    fetches image bytes. A missing variant in a partial API response is simply
    ignored; known metadata remains valid.
    """

    timestamp = to_utc(observed_at)
    entries = normalize_thumbnail_metadata(thumbnails)
    created = 0
    for variant in sorted(entries):
        entry = entries[variant]
        latest = session.scalars(
            select(VideoThumbnailObservation)
            .where(
                VideoThumbnailObservation.video_id == video_id,
                VideoThumbnailObservation.variant == variant,
                VideoThumbnailObservation.status == URL_OBSERVED,
                VideoThumbnailObservation.observed_at <= timestamp,
            )
            .order_by(
                VideoThumbnailObservation.observed_at.desc(),
                VideoThumbnailObservation.id.desc(),
            )
            .limit(1)
        ).first()
        if (
            latest is not None
            and latest.source_url == entry["url"]
            and latest.width == entry["width"]
            and latest.height == entry["height"]
        ):
            continue
        session.add(
            VideoThumbnailObservation(
                video_id=video_id,
                run_id=run_id,
                variant=variant,
                source_url=str(entry["url"]),
                observed_at=timestamp,
                fetched_at=None,
                status=URL_OBSERVED,
                width=entry["width"],
                height=entry["height"],
            )
        )
        created += 1
    if created:
        session.flush()
    return created


class ThumbnailStore:
    """Persistence service for content-addressed thumbnails and observations."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        fetcher: ThumbnailFetcher | None = None,
        file_store: ThumbnailFileStore | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config or Stage8Config()
        self.file_store = file_store or ThumbnailFileStore(
            self.config.thumbnail_storage_dir
        )
        self.fetcher = fetcher or ThumbnailFetcher(self.config, clock=clock)
        self._clock = clock

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def record_url_observations(
        self,
        video_id: str,
        thumbnails: object,
        *,
        run_id: int | None = None,
        observed_at: datetime | None = None,
    ) -> int:
        timestamp = to_utc(observed_at) if observed_at is not None else self._now()
        with self.db.session() as session:
            if session.get(Video, video_id) is None:
                raise LookupError(f"Video {video_id} does not exist")
            if run_id is not None and session.get(CollectionRun, int(run_id)) is None:
                raise LookupError(f"Collection run {run_id} does not exist")
            return record_thumbnail_metadata(
                session,
                video_id=video_id,
                thumbnails=thumbnails,
                observed_at=timestamp,
                run_id=run_id,
            )

    def _asset_is_usable(self, session: Session, asset_sha256: str | None) -> bool:
        if not asset_sha256:
            return False
        asset = session.get(ThumbnailAsset, asset_sha256)
        if asset is None:
            return False
        try:
            return self.file_store.verify(asset.relative_path, asset_sha256)
        except ThumbnailStorageError:
            return False

    def observe(
        self,
        video_id: str,
        source_url: object,
        *,
        variant: str = "maxres",
        run_id: int | None = None,
        observed_at: datetime | None = None,
    ) -> dict[str, object]:
        """Fetch a thumbnail URL safely, store content and record history.

        Disk/DB consistency rules:

        * the verified file is written first (atomic temp + fsync + rename);
        * asset row and observation row are committed in ONE transaction;
        * conditional headers are used only when the previous asset is present,
          its file is on disk with the expected SHA-256 and its observation is
          not from the future;
        * a 304 is accepted only after re-verifying the previous asset; if it
          disappeared/corrupted meanwhile, an unconditional GET is performed;
        * a corrupt existing content-addressed file is quarantined with a
          reason manifest and replaced only by freshly verified bytes.
        """

        now = to_utc(observed_at) if observed_at is not None else self._now()
        variant = str(variant).strip().lower()
        if not _VARIANT_RE.fullmatch(variant):
            raise ValueError("thumbnail variant is invalid")
        try:
            canonical_url = validate_thumbnail_url(
                source_url, expected_video_id=video_id
            )
        except ThumbnailURLValidationError:
            canonical_url = None
        requested_url = canonical_url or safe_url_for_storage(source_url)

        prior_asset_sha: str | None = None
        prior_etag: str | None = None
        prior_last_modified: str | None = None
        if canonical_url is not None:
            with self.db.session() as session:
                if session.get(Video, video_id) is None:
                    raise LookupError(f"Video {video_id} does not exist")
                if run_id is not None and session.get(CollectionRun, int(run_id)) is None:
                    raise LookupError(f"Collection run {run_id} does not exist")
                prior = session.scalars(
                    select(VideoThumbnailObservation)
                    .where(
                        VideoThumbnailObservation.video_id == video_id,
                        VideoThumbnailObservation.variant == variant,
                        VideoThumbnailObservation.status.in_(
                            (AVAILABLE, NOT_MODIFIED)
                        ),
                        VideoThumbnailObservation.source_url == canonical_url,
                        VideoThumbnailObservation.observed_at <= now,
                    )
                    .order_by(
                        VideoThumbnailObservation.observed_at.desc(),
                        VideoThumbnailObservation.id.desc(),
                    )
                    .limit(1)
                ).first()
                if prior is not None and self._asset_is_usable(
                    session, prior.asset_sha256
                ):
                    prior_asset_sha = prior.asset_sha256
                    prior_etag = prior.etag
                    prior_last_modified = prior.last_modified

        result = self.fetcher.fetch(
            canonical_url or source_url,
            expected_video_id=video_id,
            etag=prior_etag,
            last_modified=prior_last_modified,
            known_asset_sha256=prior_asset_sha,
        )
        if result.status == NOT_MODIFIED:
            # Re-verify the asset after the 304 response: if the file vanished
            # or changed on disk, do not write a false not_modified observation.
            still_valid = False
            if prior_asset_sha:
                with self.db.session() as session:
                    still_valid = self._asset_is_usable(session, prior_asset_sha)
            if not still_valid:
                result = self.fetcher.fetch(
                    canonical_url or source_url,
                    expected_video_id=video_id,
                    etag=None,
                    last_modified=None,
                    known_asset_sha256=None,
                )

        if result.status not in THUMBNAIL_STATUSES or result.status == URL_OBSERVED:
            raise ThumbnailStorageError(f"unexpected fetch status: {result.status}")

        status = result.status
        written_sha: str | None = None
        written_relative_path: str | None = None
        lock_context = (
            self.file_store.lock()
            if status in (AVAILABLE, NOT_MODIFIED)
            else nullcontext()
        )
        with lock_context:
            if status == AVAILABLE:
                if (
                    result.data is None
                    or result.mime_type is None
                    or result.image_format is None
                    or result.width is None
                    or result.height is None
                ):
                    raise ThumbnailStorageError("available fetch result is incomplete")
                info = ImageInfo(
                    mime_type=result.mime_type,
                    image_format=result.image_format,
                    extension={"jpeg": "jpg", "png": "png", "webp": "webp"}[
                        result.image_format
                    ],
                    width=result.width,
                    height=result.height,
                )
                # Atomic file write. A corrupt file at the same content address is
                # quarantined with a reason manifest, never overwritten silently.
                written_sha, written_relative_path = self.file_store.store(
                    result.data,
                    info,
                    quarantine_corrupt=True,
                    quarantined_at=now,
                )

            # ONE transaction for asset metadata and the observation. A failure
            # rolls back both DB rows; the already-verified content-addressed file
            # (if any) is an inert orphan recoverable by reconcile()/retry.
            with self.db.session() as session:
                if session.get(Video, video_id) is None:
                    raise LookupError(f"Video {video_id} does not exist")
                if run_id is not None and session.get(CollectionRun, int(run_id)) is None:
                    raise LookupError(f"Collection run {run_id} does not exist")

                asset_sha: str | None = None
                byte_size: int | None = None
                mime_type: str | None = None
                width: int | None = None
                height: int | None = None

                if status == AVAILABLE:
                    assert result.data is not None
                    assert written_sha is not None and written_relative_path is not None
                    session.execute(
                        sqlite_insert(ThumbnailAsset)
                        .values(
                            sha256=written_sha,
                            relative_path=written_relative_path,
                            byte_size=len(result.data),
                            mime_type=result.mime_type,
                            image_format=result.image_format,
                            width=result.width,
                            height=result.height,
                            created_at=now,
                        )
                        .on_conflict_do_nothing(index_elements=["sha256"])
                    )
                    asset_row = session.get(ThumbnailAsset, written_sha)
                    if asset_row is None:  # pragma: no cover - defensive
                        raise ThumbnailStorageError("failed to persist thumbnail asset row")
                    if (
                        asset_row.relative_path != written_relative_path
                        or asset_row.byte_size != len(result.data)
                        or asset_row.mime_type != result.mime_type
                        or asset_row.width != result.width
                        or asset_row.height != result.height
                    ):
                        raise ThumbnailStorageError(
                            "existing thumbnail asset metadata does not match verified bytes"
                        )
                    asset_sha = written_sha
                    byte_size = asset_row.byte_size
                    mime_type = asset_row.mime_type
                    width = asset_row.width
                    height = asset_row.height
                elif status == NOT_MODIFIED:
                    if not prior_asset_sha or not self._asset_is_usable(
                        session, prior_asset_sha
                    ):
                        raise ThumbnailStorageError(
                            "previous thumbnail asset is missing or corrupted; "
                            "not_modified observation rejected"
                        )
                    asset_row = session.get(ThumbnailAsset, prior_asset_sha)
                    if asset_row is None:  # pragma: no cover - defensive
                        raise ThumbnailStorageError("previous thumbnail asset row is missing")
                    asset_sha = prior_asset_sha
                    byte_size = asset_row.byte_size
                    mime_type = asset_row.mime_type
                    width = asset_row.width
                    height = asset_row.height

                error = (result.error or "")[:2000] if result.error else None
                if status in (AVAILABLE, NOT_MODIFIED):
                    error = None
                    etag = (result.etag[:256] if result.etag else None)
                    last_modified = (result.last_modified[:128] if result.last_modified else None)
                    final_url = (result.final_url or canonical_url or requested_url)[:4096]
                else:
                    etag = None
                    last_modified = None
                    final_url = (
                        None
                        if status == BLOCKED_URL
                        else ((result.final_url or requested_url)[:4096] or None)
                    )
                observation = VideoThumbnailObservation(
                    video_id=video_id,
                    run_id=run_id,
                    variant=variant,
                    source_url=requested_url[:4096],
                    final_url=final_url,
                    observed_at=now,
                    fetched_at=now,
                    status=status,
                    http_status=result.http_status,
                    asset_sha256=asset_sha,
                    byte_size=byte_size,
                    mime_type=mime_type,
                    width=width,
                    height=height,
                    etag=etag,
                    last_modified=last_modified,
                    error=error,
                )
                session.add(observation)
                session.flush()
                return self._observation_dict(observation)

    def _age_seconds(self, created_at: datetime, now: datetime) -> float:
        return max(0.0, (to_utc(now) - to_utc(created_at)).total_seconds())

    def reconcile(
        self,
        *,
        dry_run: bool = True,
        min_age_seconds: int = 3600,
        quarantine_corrupt: bool = True,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Detect and optionally repair filesystem/SQLite inconsistencies.

        Safe defaults: ``dry_run=True`` only reports; nothing is deleted.
        With ``dry_run=False``:

        * corrupt files referenced by an asset are moved to ``.quarantine``
          with a reason manifest when ``quarantine_corrupt=True`` (never
          silently overwritten; observations are immutable and reported);
        * asset rows with no observations and no feature references, older
          than ``min_age_seconds``, are deleted and their files removed;
        * unreferenced files and ``.tmp`` files older than the grace period
          are removed; recent files are kept in case an in-flight write has
          not committed its DB rows yet;
        * quarantine files are never touched here.
        """

        if isinstance(min_age_seconds, bool) or not isinstance(min_age_seconds, int) or min_age_seconds < 0:
            raise ValueError("min_age_seconds must be a non-negative integer")
        if dry_run:
            return self._reconcile_locked(
                dry_run=dry_run,
                min_age_seconds=min_age_seconds,
                quarantine_corrupt=quarantine_corrupt,
                now=now,
            )
        with self.file_store.lock():
            return self._reconcile_locked(
                dry_run=dry_run,
                min_age_seconds=min_age_seconds,
                quarantine_corrupt=quarantine_corrupt,
                now=now,
            )

    def _reconcile_locked(
        self,
        *,
        dry_run: bool,
        min_age_seconds: int,
        quarantine_corrupt: bool,
        now: datetime | None,
    ) -> dict[str, object]:
        reference_now = to_utc(now) if now is not None else self._now()
        threshold_timestamp = reference_now.timestamp() - float(min_age_seconds)

        with self.db.session() as session:
            assets = [self._asset_dict(row) for row in session.scalars(select(ThumbnailAsset)).all()]
            observations = [
                {
                    "id": int(row.id),
                    "video_id": row.video_id,
                    "status": row.status,
                    "asset_sha256": row.asset_sha256,
                }
                for row in session.scalars(
                    select(VideoThumbnailObservation).where(
                        VideoThumbnailObservation.asset_sha256.is_not(None)
                    )
                ).all()
            ]
            feature_refs = {
                str(sha)
                for sha in session.scalars(
                    select(VideoFeatureRecord.thumbnail_asset_sha256).where(
                        VideoFeatureRecord.thumbnail_asset_sha256.is_not(None)
                    )
                ).all()
                if sha
            }

        assets_by_sha = {str(asset["sha256"]): asset for asset in assets}
        referenced_by_observations = {
            str(item["asset_sha256"])
            for item in observations
            if item["asset_sha256"]
        }
        referenced_shas = referenced_by_observations | feature_refs

        missing_asset_files: list[str] = []
        corrupt_asset_files: list[str] = []
        quarantined_files: list[dict[str, object]] = []
        for sha in sorted(assets_by_sha):
            asset = assets_by_sha[sha]
            relative_path = str(asset["relative_path"])
            try:
                exists = self.file_store.exists(relative_path)
            except ThumbnailStorageError:
                exists = False
            if not exists:
                missing_asset_files.append(sha)
                continue
            if not self.file_store.verify(relative_path, sha):
                corrupt_asset_files.append(sha)
                if not dry_run and quarantine_corrupt:
                    try:
                        quarantined = self.file_store.quarantine(
                            relative_path,
                            reason=(
                                "referenced thumbnail asset failed SHA-256 integrity "
                                "verification during reconcile"
                            ),
                            quarantined_at=reference_now,
                        )
                        quarantined_files.append(
                            {"sha256": sha, "quarantined_path": quarantined}
                        )
                    except FileNotFoundError:
                        missing_asset_files.append(sha)

        affected_shas = set(missing_asset_files) | set(corrupt_asset_files)
        affected_observations = [
            item for item in observations if str(item["asset_sha256"]) in affected_shas
        ]

        orphan_assets = [
            asset for sha, asset in assets_by_sha.items() if sha not in referenced_shas
        ]
        removable_orphan_assets = [
            asset
            for asset in orphan_assets
            if self._age_seconds(asset["created_at"], reference_now) >= min_age_seconds
        ]
        removed_assets: list[str] = []
        removed_files: list[str] = []
        if not dry_run:
            for asset in removable_orphan_assets:
                sha = str(asset["sha256"])
                relative_path = str(asset["relative_path"])
                deleted = False
                try:
                    with self.db.session() as session:
                        current = session.get(ThumbnailAsset, sha)
                        if current is None:
                            continue
                        observation_refs = int(
                            session.scalar(
                                select(func.count())
                                .select_from(VideoThumbnailObservation)
                                .where(VideoThumbnailObservation.asset_sha256 == sha)
                            )
                            or 0
                        )
                        feature_refs_count = int(
                            session.scalar(
                                select(func.count())
                                .select_from(VideoFeatureRecord)
                                .where(VideoFeatureRecord.thumbnail_asset_sha256 == sha)
                            )
                            or 0
                        )
                        if observation_refs or feature_refs_count:
                            continue
                        session.delete(current)
                        deleted = True
                except Exception:
                    deleted = False
                if not deleted:
                    continue
                removed_assets.append(sha)
                assets_by_sha.pop(sha, None)
                try:
                    path = self.file_store.resolve(relative_path)
                except ThumbnailStorageError:
                    path = None
                if path is not None and path.is_file():
                    try:
                        path.unlink()
                        _fsync_directory(path.parent)
                        removed_files.append(relative_path)
                    except OSError:
                        pass
                # quarantined copies coinciding with the corrupt list were
                # already moved; they stay in quarantine.

        # Scan files after DB asset removal. Only files under the canonical
        # layout and outside .tmp/.quarantine are considered; anything younger
        # than the grace period is preserved for in-flight writers.
        current_asset_paths = {
            str(asset["relative_path"]) for asset in assets_by_sha.values()
        }
        orphan_files: list[str] = []
        tmp_files: list[str] = []
        if self.file_store.root.exists():
            for path in self.file_store.root.rglob("*"):
                if not path.is_file():
                    continue
                relative = path.relative_to(self.file_store.root)
                parts = relative.parts
                if any(part in ThumbnailFileStore._INTERNAL_DIRS for part in parts):
                    continue
                rel_str = relative.as_posix()
                if rel_str in current_asset_paths:
                    continue
                try:
                    old_enough = path.stat().st_mtime <= threshold_timestamp
                except OSError:
                    continue
                if not old_enough:
                    continue
                if ThumbnailFileStore._CANONICAL_RE.fullmatch(rel_str):
                    orphan_files.append(rel_str)
                    if not dry_run:
                        try:
                            path.unlink()
                            _fsync_directory(path.parent)
                            removed_files.append(rel_str)
                        except OSError:
                            pass
            tmp_dir = self.file_store.root / ".tmp"
            if tmp_dir.is_dir():
                for path in tmp_dir.iterdir():
                    if not path.is_file():
                        continue
                    try:
                        old_enough = path.stat().st_mtime <= threshold_timestamp
                    except OSError:
                        continue
                    if not old_enough:
                        continue
                    rel_str = path.relative_to(self.file_store.root).as_posix()
                    tmp_files.append(rel_str)
                    if not dry_run:
                        try:
                            path.unlink()
                            removed_files.append(rel_str)
                        except OSError:
                            pass

        return {
            "dry_run": bool(dry_run),
            "min_age_seconds": int(min_age_seconds),
            "orphan_files": sorted(orphan_files),
            "tmp_files": sorted(tmp_files),
            "orphan_assets": orphan_assets,
            "removable_orphan_assets": removable_orphan_assets,
            "missing_asset_files": sorted(set(missing_asset_files)),
            "corrupt_asset_files": sorted(set(corrupt_asset_files)),
            "observations_with_missing_or_corrupt_file": affected_observations,
            "quarantined_files": quarantined_files,
            "removed_assets": removed_assets,
            "removed_files": sorted(set(removed_files)),
        }

    @staticmethod
    def _observation_dict(row: VideoThumbnailObservation) -> dict[str, object]:
        return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    @staticmethod
    def _asset_dict(row: ThumbnailAsset) -> dict[str, object]:
        return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    def get_asset(self, sha256: str) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.get(ThumbnailAsset, sha256)
            return self._asset_dict(row) if row is not None else None

    def list_assets(self) -> list[dict[str, object]]:
        with self.db.session() as session:
            rows = session.scalars(
                select(ThumbnailAsset).order_by(ThumbnailAsset.created_at.asc())
            ).all()
            return [self._asset_dict(row) for row in rows]

    def list_observations(
        self,
        video_id: str,
        *,
        variant: str | None = None,
        as_of: datetime | None = None,
        statuses: tuple[str, ...] | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        statement = select(VideoThumbnailObservation).where(
            VideoThumbnailObservation.video_id == video_id
        )
        if variant is not None:
            statement = statement.where(VideoThumbnailObservation.variant == variant)
        if as_of is not None:
            statement = statement.where(
                VideoThumbnailObservation.observed_at <= to_utc(as_of)
            )
        if statuses:
            statement = statement.where(VideoThumbnailObservation.status.in_(statuses))
        statement = statement.order_by(
            VideoThumbnailObservation.observed_at.asc(),
            VideoThumbnailObservation.id.asc(),
        ).limit(max(1, int(limit)))
        with self.db.session() as session:
            rows = session.scalars(statement).all()
            return [self._observation_dict(row) for row in rows]

    def get_latest_observation(
        self,
        video_id: str,
        *,
        variant: str = "maxres",
        as_of: datetime | None = None,
        content_only: bool = False,
    ) -> dict[str, object] | None:
        statement = select(VideoThumbnailObservation).where(
            VideoThumbnailObservation.video_id == video_id,
            VideoThumbnailObservation.variant == variant,
        )
        if content_only:
            statement = statement.where(
                VideoThumbnailObservation.status.in_((AVAILABLE, NOT_MODIFIED))
            )
        if as_of is not None:
            statement = statement.where(
                VideoThumbnailObservation.observed_at <= to_utc(as_of)
            )
        statement = statement.order_by(
            VideoThumbnailObservation.observed_at.desc(),
            VideoThumbnailObservation.id.desc(),
        ).limit(1)
        with self.db.session() as session:
            row = session.scalars(statement).first()
            return self._observation_dict(row) if row is not None else None


__all__ = [
    "ALLOWED_THUMBNAIL_HOSTS",
    "AVAILABLE",
    "BLOCKED_URL",
    "FetchResult",
    "HTTP_ERROR",
    "INVALID_IMAGE",
    "MISSING",
    "NETWORK_ERROR",
    "NOT_MODIFIED",
    "THUMBNAIL_STATUSES",
    "TOO_LARGE",
    "ThumbnailFetcher",
    "ThumbnailFileStore",
    "ThumbnailStorageError",
    "ThumbnailStore",
    "ThumbnailURLValidationError",
    "UNSUPPORTED_MIME",
    "URL_OBSERVED",
    "normalize_thumbnail_metadata",
    "record_thumbnail_metadata",
    "safe_url_for_storage",
    "validate_thumbnail_url",
]
