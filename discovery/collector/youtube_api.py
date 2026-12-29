from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import requests

from discovery.collector.errors import (
    AUTH_REASONS,
    QUOTA_REASONS,
    AuthenticationError,
    InvalidRequestError,
    QuotaExceededError,
    RateLimitError,
    TransientAPIError,
    YouTubeAPIError,
)
from discovery.database.records import CONTENT_TYPES, SEARCH_ORDERS
from discovery.redaction import redact_text
from discovery.timeutils import to_utc

RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
VIDEO_DURATION_FILTERS = frozenset({"any", "short", "medium", "long"})
BATCH_SIZE = 50


@dataclass(frozen=True, slots=True)
class SearchPage:
    items: list[dict[str, Any]]
    next_page_token: str | None = None


def _rfc3339(value: datetime | str) -> str:
    if isinstance(value, datetime):
        return to_utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")
    return str(value)


def _chunks(items: list[str], size: int = BATCH_SIZE):
    for index in range(0, len(items), size):
        yield items[index:index + size]


class YouTubeClient:
    """YouTube Data API v3 client with bounded retries, error classification,
    batching and sanitized errors.

    ``on_request(method)`` is invoked before every HTTP attempt (including
    retries). It may raise QuotaExceededError to stop a request before it is sent.
    """

    BASE_URL = "https://www.googleapis.com/youtube/v3"

    def __init__(
        self,
        api_key: str,
        *,
        timeout: float = 20.0,
        max_retries: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
        session: object | None = None,
        sleep: Callable[[float], None] | None = None,
        base_url: str | None = None,
        on_request: Callable[[str], None] | None = None,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("YouTube API key must be a non-empty string")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if base_delay < 0 or max_delay < 0:
            raise ValueError("retry delays must not be negative")
        if max_delay < base_delay:
            raise ValueError("max_delay must be greater than or equal to base_delay")

        self.api_key = api_key.strip()
        self.timeout = float(timeout)
        self.max_retries = max_retries
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.base_url = (base_url or self.BASE_URL).rstrip("/")
        self._owns_session = session is None
        self.session = session if session is not None else requests.Session()
        self._sleep = sleep if sleep is not None else time.sleep
        self.on_request = on_request

    def __repr__(self) -> str:
        return f"YouTubeClient(base_url={self.base_url!r}, api_key='***')"

    def __enter__(self) -> YouTubeClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_session and hasattr(self.session, "close"):
            self.session.close()

    # ------------------------------------------------------------- transport

    def _redact(self, value: object) -> str:
        return redact_text(value, self.api_key)

    def _notify_request(self, method: str) -> None:
        if self.on_request is not None:
            self.on_request(method)

    def _delay(self, retry_index: int, retry_after: object = None) -> float:
        delay = min(self.max_delay, self.base_delay * (2 ** retry_index))
        if retry_after is not None:
            try:
                server_delay = float(retry_after)
            except (TypeError, ValueError):
                server_delay = -1.0
            if server_delay >= 0:
                delay = max(delay, server_delay)
        return min(self.max_delay, delay)

    @staticmethod
    def _decode_json(response: object) -> object | None:
        try:
            return response.json()  # type: ignore[attr-defined]
        except (ValueError, TypeError):
            return None

    def _classify_http_error(
        self, response: object, payload: object | None, method: str
    ) -> YouTubeAPIError:
        status = int(getattr(response, "status_code", 0) or 0)
        error_object: Mapping[str, Any] = {}
        if isinstance(payload, Mapping) and isinstance(payload.get("error"), Mapping):
            error_object = payload["error"]
        reasons: list[str] = []
        raw_errors = error_object.get("errors")
        if isinstance(raw_errors, list):
            for item in raw_errors:
                if isinstance(item, Mapping) and isinstance(item.get("reason"), str):
                    reasons.append(item["reason"])
        reason_set = set(reasons)

        raw_message = error_object.get("message")
        if not isinstance(raw_message, str) or not raw_message.strip():
            raw_message = str(getattr(response, "text", "") or "Unknown YouTube API error")
        message = self._redact(raw_message)[:500]
        full_message = f"YouTube API error during {method} (HTTP {status}): {message}"
        details = {
            "status_code": status,
            "reasons": tuple(dict.fromkeys(reasons)),
            "method": method,
        }
        lowered_message = message.lower()
        message_says_quota = status == 403 and (
            "quota" in lowered_message or "daily limit" in lowered_message
        )
        message_says_invalid_key = (
            status in {400, 401, 403}
            and "api key" in lowered_message
            and ("not valid" in lowered_message or "invalid" in lowered_message)
        )
        message_says_rate_limit = status == 403 and "rate limit" in lowered_message

        if reason_set & QUOTA_REASONS or message_says_quota:
            return QuotaExceededError(full_message, **details)
        if (
            status == 401
            or reason_set & AUTH_REASONS
            or message_says_invalid_key
        ):
            return AuthenticationError(full_message, **details)
        if status == 429 or reason_set & RATE_LIMIT_REASONS or message_says_rate_limit:
            return RateLimitError(full_message, **details)
        if status >= 500:
            return TransientAPIError(full_message, **details)
        return InvalidRequestError(full_message, **details)

    def _get(self, endpoint: str, params: Mapping[str, object], *, method: str) -> dict[str, Any]:
        request_params = dict(params)
        request_params["key"] = self.api_key
        url = f"{self.base_url}/{endpoint}"
        attempt = 0

        while True:
            # A local quota guard may raise here before any network traffic.
            self._notify_request(method)

            response: object | None = None
            try:
                response = self.session.get(  # type: ignore[attr-defined]
                    url, params=request_params, timeout=self.timeout
                )
            except (requests.RequestException, OSError) as exc:
                error: YouTubeAPIError = TransientAPIError(
                    self._redact(
                        f"Network error during {method}: {type(exc).__name__}: {exc}"
                    )[:500],
                    method=method,
                )
            else:
                payload = self._decode_json(response)
                status = int(getattr(response, "status_code", 0) or 0)
                if 200 <= status < 300:
                    if isinstance(payload, Mapping):
                        return dict(payload)
                    error = TransientAPIError(
                        f"Malformed JSON response during {method} (HTTP {status})",
                        status_code=status,
                        method=method,
                    )
                else:
                    error = self._classify_http_error(response, payload, method)

            if error.retryable and attempt < self.max_retries:
                retry_after = None
                if response is not None:
                    headers = getattr(response, "headers", None)
                    if headers is not None and hasattr(headers, "get"):
                        retry_after = headers.get("Retry-After")
                self._sleep(self._delay(attempt, retry_after))
                attempt += 1
                continue
            # Suppress chained requests exceptions: they contain the full URL
            # with the API key in query parameters.
            raise error from None

    # --------------------------------------------------------------- methods

    def search_videos(
        self,
        query: str,
        published_after: datetime | str | None = None,
        max_results: int = 25,
        *,
        language: str | None = None,
        region: str | None = None,
        order: str = "date",
        category_id: str | None = None,
        content_type: str = "any",
        page_token: str | None = None,
        published_before: datetime | str | None = None,
        video_duration: str | None = None,
    ) -> SearchPage:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if isinstance(max_results, bool) or not isinstance(max_results, int) or not 1 <= max_results <= 50:
            raise ValueError("max_results must be between 1 and 50")
        if order not in SEARCH_ORDERS:
            raise ValueError("Unsupported search order: " + str(order))
        if content_type not in CONTENT_TYPES:
            raise ValueError("Unsupported content_type: " + str(content_type))
        if video_duration is not None and video_duration not in VIDEO_DURATION_FILTERS:
            raise ValueError("Unsupported video_duration filter: " + str(video_duration))

        params: dict[str, object] = {
            "part": "snippet",
            "type": "video",
            "q": query.strip(),
            "order": order,
            "maxResults": max_results,
        }
        if published_after is not None:
            params["publishedAfter"] = _rfc3339(published_after)
        if published_before is not None:
            params["publishedBefore"] = _rfc3339(published_before)
        if language:
            params["relevanceLanguage"] = language
        if region:
            params["regionCode"] = region.upper()
        if category_id:
            params["videoCategoryId"] = str(category_id)
        if page_token:
            params["pageToken"] = page_token
        duration_filter = video_duration
        if duration_filter is None and content_type == "short_candidate":
            # YouTube's API filter is <4 minutes, not a Shorts flag. It is only
            # a coarse narrowing filter; local classification remains heuristic.
            duration_filter = "short"
        if duration_filter and duration_filter != "any":
            params["videoDuration"] = duration_filter

        payload = self._get("search", params, method="search.list")
        raw_items = payload.get("items")
        items: list[dict[str, Any]] = []
        if isinstance(raw_items, list):
            items = [dict(item) for item in raw_items if isinstance(item, Mapping)]
        next_token = payload.get("nextPageToken")
        next_page_token = next_token if isinstance(next_token, str) and next_token else None
        return SearchPage(items=items, next_page_token=next_page_token)

    def get_videos(self, video_ids: Iterable[str]) -> list[dict[str, Any]]:
        ids = list(
            dict.fromkeys(
                video_id.strip()
                for video_id in video_ids
                if isinstance(video_id, str) and video_id.strip()
            )
        )
        results: list[dict[str, Any]] = []
        for batch in _chunks(ids):
            payload = self._get(
                "videos",
                {
                    "part": "snippet,statistics,contentDetails,topicDetails",
                    "id": ",".join(batch),
                    "maxResults": len(batch),
                },
                method="videos.list",
            )
            items = payload.get("items")
            if isinstance(items, list):
                results.extend(dict(item) for item in items if isinstance(item, Mapping))
        return results

    def get_channels(self, channel_ids: Iterable[str]) -> list[dict[str, Any]]:
        ids = list(
            dict.fromkeys(
                channel_id.strip()
                for channel_id in channel_ids
                if isinstance(channel_id, str) and channel_id.strip()
            )
        )
        results: list[dict[str, Any]] = []
        for batch in _chunks(ids):
            payload = self._get(
                "channels",
                {
                    "part": "snippet,statistics,brandingSettings",
                    "id": ",".join(batch),
                    "maxResults": len(batch),
                },
                method="channels.list",
            )
            items = payload.get("items")
            if isinstance(items, list):
                results.extend(dict(item) for item in items if isinstance(item, Mapping))
        return results


__all__ = [
    "AuthenticationError",
    "InvalidRequestError",
    "QuotaExceededError",
    "RateLimitError",
    "SearchPage",
    "TransientAPIError",
    "YouTubeAPIError",
    "YouTubeClient",
]
