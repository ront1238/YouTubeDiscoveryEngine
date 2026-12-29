"""Channel avatar/banner observations and local visual feature extraction."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import datetime
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from sqlalchemy import select

from discovery.database.models import (
    Channel,
    ChannelFeatureRecord,
    ChannelImageObservation,
    ThumbnailAsset,
)
from discovery.patterns.config import Stage8Config
from discovery.patterns.visual import analyze_image
from discovery.timeutils import to_utc, utc_now
from discovery.vision.images import (
    ALLOWED_IMAGE_MIME_TYPES,
    ImageInspectionError,
    inspect_image,
)
from discovery.vision.thumbnails import (
    AVAILABLE,
    BLOCKED_URL,
    HTTP_ERROR,
    INVALID_IMAGE,
    MISSING,
    NETWORK_ERROR,
    NOT_MODIFIED,
    TOO_LARGE,
    UNSUPPORTED_MIME,
    FetchResult,
    ThumbnailFileStore,
    ThumbnailStorageError,
    _TooLarge,
    _close_response,
    _header,
    _read_limited,
)

ALLOWED_CHANNEL_IMAGE_HOSTS = frozenset(
    {
        "yt3.ggpht.com",
        "yt3.googleusercontent.com",
        "ytimg.com",
        "i.ytimg.com",
    }
)
CHANNEL_IMAGE_KINDS = ("avatar", "banner")


class ChannelImageURLValidationError(ValueError):
    pass


def validate_channel_image_url(url: object) -> str:
    if not isinstance(url, str) or url != url.strip() or not url:
        raise ChannelImageURLValidationError("channel image URL is invalid")
    if len(url) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ChannelImageURLValidationError("channel image URL has invalid characters")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ChannelImageURLValidationError("channel image URL is malformed") from exc
    if parsed.scheme.lower() != "https":
        raise ChannelImageURLValidationError("channel image URL must use https")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_CHANNEL_IMAGE_HOSTS:
        raise ChannelImageURLValidationError("channel image host is not allowlisted")
    if parsed.username is not None or parsed.password is not None or port is not None:
        raise ChannelImageURLValidationError("channel image URL authority is not allowed")
    if parsed.fragment:
        raise ChannelImageURLValidationError("channel image URL must not have a fragment")
    if not parsed.path or parsed.path == "/":
        raise ChannelImageURLValidationError("channel image URL path is missing")
    return urlunsplit(("https", host, parsed.path, parsed.query, ""))


class ChannelImageFetcher:
    """Bounded host-allowlisted image fetcher for channel branding images."""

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

    def fetch(self, url: object) -> FetchResult:
        try:
            current_url = validate_channel_image_url(url)
        except ChannelImageURLValidationError as exc:
            return FetchResult(status=BLOCKED_URL, final_url=str(url or "")[:512], error=str(exc)[:500])
        session = self._get_session()
        redirects = 0
        while True:
            response: object | None = None
            try:
                try:
                    response = session.get(  # type: ignore[attr-defined]
                        current_url,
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
                headers = getattr(response, "headers", {})
                if status in {301, 302, 303, 307, 308}:
                    if redirects >= self.config.thumbnail_max_redirects:
                        return FetchResult(status=HTTP_ERROR, http_status=status, final_url=current_url, error="too many redirects")
                    location = _header(headers, "Location")
                    if not location:
                        return FetchResult(status=HTTP_ERROR, http_status=status, final_url=current_url, error="redirect without Location")
                    try:
                        current_url = validate_channel_image_url(urljoin(current_url, location))
                    except ChannelImageURLValidationError as exc:
                        return FetchResult(status=BLOCKED_URL, http_status=status, final_url=current_url, error="blocked redirect: " + str(exc)[:400])
                    redirects += 1
                    continue
                if status in {404, 410}:
                    return FetchResult(status=MISSING, http_status=status, final_url=current_url, error=f"HTTP {status}")
                if status != 200:
                    return FetchResult(status=HTTP_ERROR, http_status=status, final_url=current_url, error=f"HTTP {status}")
                declared_mime = (_header(headers, "Content-Type") or "").split(";", 1)[0].strip().lower()
                if declared_mime not in ALLOWED_IMAGE_MIME_TYPES:
                    return FetchResult(status=UNSUPPORTED_MIME, http_status=status, final_url=current_url, error="unsupported or missing Content-Type")
                try:
                    data = _read_limited(response, self.config.thumbnail_max_bytes)
                except _TooLarge:
                    return FetchResult(status=TOO_LARGE, http_status=status, final_url=current_url, error="response body exceeds configured maximum")
                except (requests.RequestException, OSError) as exc:
                    return FetchResult(status=NETWORK_ERROR, http_status=status, final_url=current_url, error=f"network read error: {type(exc).__name__}")
                if not data:
                    return FetchResult(status=INVALID_IMAGE, http_status=status, final_url=current_url, error="empty image payload")
                try:
                    info = inspect_image(
                        data,
                        declared_mime=declared_mime,
                        max_width=self.config.thumbnail_max_width,
                        max_height=self.config.thumbnail_max_height,
                        max_pixels=self.config.thumbnail_max_pixels,
                    )
                except ImageInspectionError as exc:
                    return FetchResult(status=INVALID_IMAGE, http_status=status, final_url=current_url, error=str(exc)[:500])
                return FetchResult(
                    status=AVAILABLE,
                    http_status=status,
                    final_url=current_url,
                    data=data,
                    mime_type=info.mime_type,
                    image_format=info.image_format,
                    width=info.width,
                    height=info.height,
                    etag=_header(headers, "ETag"),
                    last_modified=_header(headers, "Last-Modified"),
                )
            finally:
                if response is not None:
                    _close_response(response)


class ChannelImageStore:
    """Store fetched channel images using the shared content-addressed asset store."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        fetcher: ChannelImageFetcher | None = None,
        file_store: ThumbnailFileStore | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config or Stage8Config()
        self.file_store = file_store or ThumbnailFileStore(self.config.thumbnail_storage_dir)
        self.fetcher = fetcher or ChannelImageFetcher(self.config, clock=clock)
        self._clock = clock

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def observe(
        self,
        channel_id: str,
        source_url: object,
        *,
        kind: str,
        observed_at: datetime | None = None,
    ) -> dict[str, object]:
        kind = str(kind).strip().lower()
        if kind not in CHANNEL_IMAGE_KINDS:
            raise ValueError("channel image kind must be 'avatar' or 'banner'")
        timestamp = to_utc(observed_at) if observed_at is not None else self._now()
        with self.db.session() as session:
            if session.get(Channel, channel_id) is None:
                raise LookupError(f"Channel {channel_id} does not exist")
        try:
            canonical = validate_channel_image_url(source_url)
        except ChannelImageURLValidationError:
            canonical = None
        requested_url = canonical or str(source_url or "<invalid-url>")[:512]
        result = self.fetcher.fetch(canonical or source_url)
        fetched_at = self._now()
        asset_sha: str | None = None
        if result.status == AVAILABLE and result.data is not None and result.mime_type:
            try:
                info = inspect_image(
                    result.data,
                    declared_mime=result.mime_type,
                    max_width=self.config.thumbnail_max_width,
                    max_height=self.config.thumbnail_max_height,
                    max_pixels=self.config.thumbnail_max_pixels,
                )
                with self.file_store.lock():
                    asset_sha, relative = self.file_store.store(
                        result.data, info, quarantine_corrupt=True, quarantined_at=fetched_at
                    )
                    with self.db.session() as session:
                        existing_asset = session.get(ThumbnailAsset, asset_sha)
                        if existing_asset is None:
                            session.add(
                                ThumbnailAsset(
                                    sha256=asset_sha,
                                    relative_path=relative,
                                    byte_size=len(result.data),
                                    mime_type=info.mime_type,
                                    image_format=info.image_format,
                                    width=info.width,
                                    height=info.height,
                                    created_at=fetched_at,
                                )
                            )
                            session.flush()
                        observation = ChannelImageObservation(
                            channel_id=channel_id,
                            image_kind=kind,
                            source_url=requested_url,
                            final_url=result.final_url,
                            observed_at=timestamp,
                            fetched_at=fetched_at,
                            status=result.status,
                            http_status=result.http_status,
                            asset_sha256=asset_sha,
                            byte_size=len(result.data),
                            mime_type=info.mime_type,
                            width=info.width,
                            height=info.height,
                        )
                        session.add(observation)
                        session.flush()
                        return {c.name: getattr(observation, c.name) for c in observation.__table__.columns}
            except (ThumbnailStorageError, OSError, ImageInspectionError) as exc:
                result = FetchResult(
                    status=INVALID_IMAGE,
                    http_status=result.http_status,
                    final_url=result.final_url,
                    error=str(exc)[:500],
                )
        with self.db.session() as session:
            observation = ChannelImageObservation(
                channel_id=channel_id,
                image_kind=kind,
                source_url=requested_url,
                final_url=result.final_url,
                observed_at=timestamp,
                fetched_at=fetched_at,
                status=result.status,
                http_status=result.http_status,
                asset_sha256=None,
                error=result.error,
            )
            session.add(observation)
            session.flush()
            return {c.name: getattr(observation, c.name) for c in observation.__table__.columns}


class ChannelVisualFeatureExtractor:
    """Extract deterministic local visual descriptors for channel images."""

    def __init__(
        self,
        database,
        config: Stage8Config | None = None,
        *,
        file_store: ThumbnailFileStore | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = database
        self.config = config or Stage8Config()
        self.file_store = file_store or ThumbnailFileStore(self.config.thumbnail_storage_dir)
        self._clock = clock

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def extract(
        self,
        channel_id: str,
        observation_id: int,
        *,
        extracted_at: datetime | None = None,
    ) -> dict[str, object]:
        from io import BytesIO
        from PIL import Image

        timestamp = to_utc(extracted_at) if extracted_at is not None else self._now()
        with self.db.session() as session:
            observation = session.get(ChannelImageObservation, int(observation_id))
            if observation is None:
                raise LookupError(f"Channel image observation {observation_id} does not exist")
            if observation.channel_id != channel_id:
                raise ValueError("channel image observation belongs to another channel")
            if observation.status not in {AVAILABLE, NOT_MODIFIED} or not observation.asset_sha256:
                return {"status": "skipped_missing_source", "feature_id": None}
            if observation.fetched_at is not None and to_utc(observation.fetched_at) > timestamp:
                return {"status": "skipped_missing_source", "feature_id": None}
            asset = session.get(ThumbnailAsset, observation.asset_sha256)
            if asset is None:
                raise LookupError("channel image asset metadata is missing")
            kind = observation.image_kind
            asset_payload = {
                "sha256": asset.sha256,
                "relative_path": asset.relative_path,
            }
            observed_at = to_utc(observation.fetched_at or observation.observed_at)
        path = self.file_store.resolve(asset_payload["relative_path"])
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != asset_payload["sha256"]:
            raise RuntimeError("channel image asset failed SHA-256 verification")
        with Image.open(BytesIO(data)) as image:
            image.load()
            result = analyze_image(image)
        result_hash = hashlib.sha256(
            json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        with self.db.session() as session:
            existing = session.scalars(
                select(ChannelFeatureRecord).where(
                    ChannelFeatureRecord.channel_id == channel_id,
                    ChannelFeatureRecord.image_kind == kind,
                    ChannelFeatureRecord.feature_type == f"channel_{kind}_visual",
                    ChannelFeatureRecord.feature_version == "visual-style-v1",
                    ChannelFeatureRecord.algorithm_version == "pillow-local-visual-1.0",
                    ChannelFeatureRecord.source_hash == asset_payload["sha256"],
                )
            ).first()
            if existing is not None:
                if existing.result_hash != result_hash:
                    raise ValueError("existing channel visual feature differs for same source/version")
                return {"status": "extracted", "feature_id": int(existing.id), "created": False}
            row = ChannelFeatureRecord(
                channel_id=channel_id,
                image_kind=kind,
                feature_type=f"channel_{kind}_visual",
                feature_version="visual-style-v1",
                algorithm_version="pillow-local-visual-1.0",
                source_asset_sha256=asset_payload["sha256"],
                source_hash=asset_payload["sha256"],
                input_as_of=observed_at,
                extracted_at=timestamp,
                strict_as_of_eligible=observed_at <= timestamp,
                result=result,
                result_hash=result_hash,
                provenance={
                    "feature_class": "factual",
                    "interpretation": None,
                    "method": "pillow_local_visual_descriptors",
                    "limitations": [
                        "skin_tone_heuristic_is_not_face_identity_recognition",
                        "no_ocr_or_semantic_vision_model",
                    ],
                },
            )
            session.add(row)
            session.flush()
            return {"status": "extracted", "feature_id": int(row.id), "created": True}


__all__ = [
    "ALLOWED_CHANNEL_IMAGE_HOSTS",
    "CHANNEL_IMAGE_KINDS",
    "ChannelImageFetcher",
    "ChannelImageStore",
    "ChannelImageURLValidationError",
    "ChannelVisualFeatureExtractor",
    "validate_channel_image_url",
]
