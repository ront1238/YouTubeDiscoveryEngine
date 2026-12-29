from __future__ import annotations

from collections import deque
from datetime import datetime, timezone

import pytest
import requests

from discovery.collector import (
    AuthenticationError,
    InvalidRequestError,
    QuotaExceededError,
    RateLimitError,
    TransientAPIError,
    YouTubeAPIError,
    YouTubeClient,
    safe_error_message,
)

UTC = timezone.utc
SECRET = "SECRET-KEY-123"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: object | None = None,
        *,
        headers: dict[str, str] | None = None,
        text: str = "",
        json_error: bool = False,
    ) -> None:
        self.status_code = status_code
        self.payload = payload
        self.headers = headers or {}
        self.text = text
        self.json_error = json_error

    def json(self):
        if self.json_error:
            raise ValueError("invalid json")
        return self.payload


class FakeSession:
    def __init__(self, responses: list[object]) -> None:
        self.responses = deque(responses)
        self.calls: list[dict] = []
        self.closed = False

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        if not self.responses:
            raise AssertionError("Unexpected extra HTTP request")
        item = self.responses.popleft()
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


def error_payload(reason: str, message: str = "API error") -> dict:
    return {
        "error": {
            "code": 403,
            "message": message,
            "errors": [{"reason": reason, "message": message}],
        }
    }


def make_client(session, **overrides) -> tuple[YouTubeClient, list[float], list[str]]:
    sleeps: list[float] = []
    requests_seen: list[str] = []
    options = {
        "timeout": 7.5,
        "max_retries": 3,
        "base_delay": 1.0,
        "max_delay": 8.0,
        "session": session,
        "sleep": sleeps.append,
        "on_request": requests_seen.append,
    }
    options.update(overrides)
    return YouTubeClient(SECRET, **options), sleeps, requests_seen


def test_search_sends_profile_parameters_and_parses_next_page_token():
    session = FakeSession(
        [
            FakeResponse(
                payload={
                    "items": [{"id": {"videoId": "v1"}, "snippet": {"title": "T"}}],
                    "nextPageToken": "next-token",
                }
            )
        ]
    )
    client, sleeps, requests_seen = make_client(session)

    page = client.search_videos(
        "  cats  ",
        datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC),
        10,
        language="en",
        region="us",
        order="viewCount",
        category_id="15",
        content_type="short_candidate",
        page_token="current-token",
    )

    assert page.items == [{"id": {"videoId": "v1"}, "snippet": {"title": "T"}}]
    assert page.next_page_token == "next-token"
    assert sleeps == []
    assert requests_seen == ["search.list"]
    call = session.calls[0]
    assert call["url"] == "https://www.googleapis.com/youtube/v3/search"
    assert call["timeout"] == 7.5
    params = call["params"]
    assert params["part"] == "snippet"
    assert params["type"] == "video"
    assert params["q"] == "cats"
    assert params["order"] == "viewCount"
    assert params["maxResults"] == 10
    assert params["publishedAfter"] == "2026-01-01T12:00:00Z"
    assert params["relevanceLanguage"] == "en"
    assert params["regionCode"] == "US"
    assert params["videoCategoryId"] == "15"
    assert params["pageToken"] == "current-token"
    assert params["videoDuration"] == "short"  # coarse filter for short_candidate
    assert params["key"] == SECRET


def test_search_for_long_form_does_not_apply_youtube_short_filter():
    session = FakeSession([FakeResponse(payload={"items": []})])
    client, _, _ = make_client(session)
    page = client.search_videos("documentary", content_type="long_form")
    assert page.items == []
    assert page.next_page_token is None
    assert "videoDuration" not in session.calls[0]["params"]
    assert "relevanceLanguage" not in session.calls[0]["params"]
    assert "regionCode" not in session.calls[0]["params"]
    assert "pageToken" not in session.calls[0]["params"]


def test_get_videos_batches_by_50_and_deduplicates_ids():
    ids = [f"video-{index:03d}" for index in range(120)]
    responses = [
        FakeResponse(payload={"items": [{"id": video_id} for video_id in batch]})
        for batch in (ids[:50], ids[50:100], ids[100:])
    ]
    session = FakeSession(responses)
    client, _, requests_seen = make_client(session)
    results = client.get_videos(ids + ids[:5])

    assert len(results) == 120
    assert requests_seen == ["videos.list", "videos.list", "videos.list"]
    assert len(session.calls) == 3
    assert [len(call["params"]["id"].split(",")) for call in session.calls] == [50, 50, 20]
    for call in session.calls:
        assert call["url"].endswith("/videos")
        assert call["params"]["part"] == "snippet,statistics,contentDetails,topicDetails"
        assert call["params"]["maxResults"] == len(call["params"]["id"].split(","))
        assert call["params"]["maxResults"] <= 50
    assert session.calls[0]["params"]["id"].split(",")[0] == "video-000"
    assert session.calls[2]["params"]["id"].split(",")[-1] == "video-119"


def test_get_channels_batches_by_50():
    ids = [f"channel-{index}" for index in range(101)]
    responses = [
        FakeResponse(payload={"items": [{"id": channel_id} for channel_id in batch]})
        for batch in (ids[:50], ids[50:100], ids[100:])
    ]
    session = FakeSession(responses)
    client, _, requests_seen = make_client(session)
    results = client.get_channels(ids)
    assert len(results) == 101
    assert requests_seen == ["channels.list"] * 3
    assert [len(call["params"]["id"].split(",")) for call in session.calls] == [50, 50, 1]
    assert all(
        call["params"]["part"] == "snippet,statistics,brandingSettings"
        for call in session.calls
    )


def test_empty_batches_make_no_requests():
    session = FakeSession([])
    client, _, _ = make_client(session)
    assert client.get_videos([]) == []
    assert client.get_channels(["", "  "]) == []
    assert session.calls == []


def test_503_and_429_are_retried_with_exponential_backoff():
    session = FakeSession(
        [
            FakeResponse(503, {"error": {"message": "backend"}}, text="unavailable"),
            FakeResponse(
                429,
                error_payload("rateLimitExceeded", "Too many requests"),
                headers={"Retry-After": "5"},
            ),
            FakeResponse(payload={"items": [{"id": {"videoId": "v1"}}]}),
        ]
    )
    client, sleeps, requests_seen = make_client(session)

    page = client.search_videos("cats")

    assert page.items == [{"id": {"videoId": "v1"}}]
    assert sleeps == [1.0, 5.0]  # 2nd delay honours Retry-After, capped at max_delay
    assert len(session.calls) == 3
    # Every HTTP attempt, including retries, passes through the quota callback.
    assert requests_seen == ["search.list", "search.list", "search.list"]


def test_retry_exhaustion_is_bounded_and_classified():
    session = FakeSession([FakeResponse(503, {"error": {"message": "backend"}}) for _ in range(4)])
    client, sleeps, requests_seen = make_client(session, max_retries=3)

    with pytest.raises(TransientAPIError) as exc_info:
        client.get_videos(["v1"])

    error = exc_info.value
    assert error.category == "transient"
    assert error.retryable is True and error.fatal is False
    assert error.status_code == 503
    assert error.method == "videos.list"
    assert len(session.calls) == 4  # initial attempt + 3 retries
    assert sleeps == [1.0, 2.0, 4.0]
    assert requests_seen == ["videos.list"] * 4


def test_429_exhaustion_raises_rate_limit_error():
    session = FakeSession([FakeResponse(429, {"error": {"message": "slow down"}}) for _ in range(3)])
    client, sleeps, _ = make_client(session, max_retries=2)

    with pytest.raises(RateLimitError) as exc_info:
        client.search_videos("q")

    assert exc_info.value.category == "rate_limit"
    assert exc_info.value.retryable is True
    assert len(session.calls) == 3
    assert sleeps == [1.0, 2.0]


def test_retry_delay_is_capped_by_max_delay():
    session = FakeSession(
        [
            FakeResponse(503, {"error": {"message": "backend"}}),
            FakeResponse(503, {"error": {"message": "backend"}}),
            FakeResponse(payload={"items": []}),
        ]
    )
    client, sleeps, _ = make_client(session, base_delay=2.0, max_delay=3.0, max_retries=2)
    client.get_channels(["c1"])
    assert sleeps == [2.0, 3.0]


def test_network_errors_are_retried_and_never_expose_the_api_key():
    leaky = (
        "HTTPSConnectionPool(host='www.googleapis.com'): Max retries exceeded with url: "
        f"/youtube/v3/search?key={SECRET}&q=cats"
    )
    session = FakeSession([requests.ConnectionError(leaky), FakeResponse(payload={"items": []})])
    client, sleeps, requests_seen = make_client(session)
    page = client.search_videos("cats")
    assert page.items == []
    assert sleeps == [1.0]
    assert len(session.calls) == 2
    assert requests_seen == ["search.list", "search.list"]

    failing_session = FakeSession([requests.ConnectionError(leaky), requests.Timeout(leaky)])
    failing_client, failing_sleeps, _ = make_client(failing_session, max_retries=1)
    with pytest.raises(TransientAPIError) as exc_info:
        failing_client.get_videos(["v1"])

    error = exc_info.value
    assert error.category == "transient"
    assert error.retryable is True
    assert error.method == "videos.list"
    assert SECRET not in str(error)
    assert "***" in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None
    assert error.__suppress_context__ is True
    assert failing_sleeps == [1.0]
    assert len(failing_session.calls) == 2
    assert SECRET not in repr(failing_client)
    assert SECRET not in safe_error_message(error, SECRET)


def test_quota_exceeded_is_fatal_and_not_retried():
    payload = error_payload("quotaExceeded", f"Quota exceeded for key={SECRET}")
    session = FakeSession([FakeResponse(403, payload)])
    client, sleeps, requests_seen = make_client(session, max_retries=5)

    with pytest.raises(QuotaExceededError) as exc_info:
        client.search_videos("cats")

    error = exc_info.value
    assert error.category == "quota_exceeded"
    assert error.fatal is True and error.retryable is False
    assert error.status_code == 403
    assert error.reasons == ("quotaExceeded",)
    assert len(session.calls) == 1
    assert sleeps == []
    assert requests_seen == ["search.list"]
    assert SECRET not in str(error)
    assert "key=***" in str(error)


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (400, "keyInvalid"),
        (403, "accessNotConfigured"),
        (403, "ipRefererBlocked"),
        (401, "authError"),
    ],
)
def test_authentication_errors_are_fatal_and_not_retried(status, reason):
    payload = error_payload(reason, f"bad credentials key={SECRET}")
    session = FakeSession([FakeResponse(status, payload)])
    client, sleeps, requests_seen = make_client(session, max_retries=3)

    with pytest.raises(AuthenticationError) as exc_info:
        client.get_channels(["c1"])

    error = exc_info.value
    assert error.category == "authentication"
    assert error.fatal is True and error.retryable is False
    assert len(session.calls) == 1
    assert sleeps == []
    assert requests_seen == ["channels.list"]
    assert SECRET not in str(error)


@pytest.mark.parametrize(
    ("status", "reason"),
    [(400, "invalidParameter"), (404, "videoNotFound"), (403, "forbidden")],
)
def test_permanent_4xx_errors_are_classified_and_not_retried(status, reason):
    session = FakeSession([FakeResponse(status, error_payload(reason, "permanent problem"))])
    client, sleeps, requests_seen = make_client(session, max_retries=3)

    with pytest.raises(InvalidRequestError) as exc_info:
        client.get_videos(["v1"])

    error = exc_info.value
    assert error.category == "invalid_request"
    assert error.retryable is False and error.fatal is False
    assert len(session.calls) == 1
    assert sleeps == []
    assert requests_seen == ["videos.list"]


def test_403_rate_limit_reason_is_retried_then_succeeds():
    session = FakeSession(
        [
            FakeResponse(403, error_payload("rateLimitExceeded", "slow down")),
            FakeResponse(payload={"items": []}),
        ]
    )
    client, sleeps, _ = make_client(session)
    assert client.search_videos("q").items == []
    assert sleeps == [1.0]
    assert len(session.calls) == 2


def test_malformed_json_in_success_response_is_retried_and_bounded():
    session = FakeSession(
        [FakeResponse(200, json_error=True), FakeResponse(200, json_error=True)]
    )
    client, sleeps, requests_seen = make_client(session, max_retries=1)

    with pytest.raises(TransientAPIError) as exc_info:
        client.search_videos("q")

    assert "Malformed JSON" in str(exc_info.value)
    assert exc_info.value.retryable is True
    assert len(session.calls) == 2
    assert sleeps == [1.0]
    assert requests_seen == ["search.list", "search.list"]


def test_error_text_with_key_is_redacted_even_without_structured_message():
    session = FakeSession(
        [FakeResponse(500, text=f"upstream failed for https://x?key={SECRET}&q=a")]
    )
    client, sleeps, _ = make_client(session, max_retries=0)
    with pytest.raises(TransientAPIError) as exc_info:
        client.search_videos("q")
    assert SECRET not in str(exc_info.value)
    assert "key=***" in str(exc_info.value)
    assert sleeps == []


def test_on_request_callback_can_stop_a_call_before_network_traffic():
    def guard(method):
        raise QuotaExceededError("Local quota guard reached", method=method, category="local_quota")

    session = FakeSession([FakeResponse(payload={"items": []})])
    client, sleeps, _ = make_client(session, on_request=guard)
    with pytest.raises(QuotaExceededError) as exc_info:
        client.search_videos("q")
    assert exc_info.value.category == "local_quota"
    assert session.calls == []
    assert sleeps == []


def test_client_validates_arguments():
    with pytest.raises(ValueError):
        YouTubeClient("  ")
    with pytest.raises(ValueError):
        YouTubeClient(SECRET, max_retries=-1)
    with pytest.raises(ValueError):
        YouTubeClient(SECRET, timeout=0)
    with pytest.raises(ValueError):
        YouTubeClient(SECRET, base_delay=5, max_delay=1)
    client, _, _ = make_client(FakeSession([]))
    with pytest.raises(ValueError):
        client.search_videos("")
    for bad in (0, 51, True):
        with pytest.raises(ValueError):
            client.search_videos("q", max_results=bad)
    with pytest.raises(ValueError):
        client.search_videos("q", order="newest")
    with pytest.raises(ValueError):
        client.search_videos("q", content_type="shorts")
    with pytest.raises(ValueError):
        client.search_videos("q", video_duration="forever")


def test_owned_session_is_closed_by_close():
    class CloseableSession(FakeSession):
        pass

    session = CloseableSession([])
    client = YouTubeClient(SECRET, session=session)
    client.close()
    assert session.closed is False  # externally supplied session is not owned

    created = []

    class DummyOwnedSession:
        def close(self):
            created.append("closed")

    class DummyRequestsSession:
        def close(self):
            created.append("closed")

    client2 = YouTubeClient(SECRET)
    client2.session = DummyRequestsSession()  # type: ignore[assignment]
    client2.close()
    assert created == ["closed"]


def test_quota_and_invalid_key_fallbacks_when_errors_reason_list_is_absent():
    quota_session = FakeSession(
        [
            FakeResponse(
                403,
                {"error": {"message": "The request cannot be completed because you have exceeded your quota."}},
            )
        ]
    )
    quota_client, quota_sleeps, _ = make_client(quota_session, max_retries=2)
    with pytest.raises(QuotaExceededError):
        quota_client.search_videos("q")
    assert len(quota_session.calls) == 1
    assert quota_sleeps == []

    key_session = FakeSession(
        [
            FakeResponse(
                400,
                {"error": {"message": "API key not valid. Please pass a valid API key."}},
            )
        ]
    )
    key_client, key_sleeps, _ = make_client(key_session, max_retries=2)
    with pytest.raises(AuthenticationError):
        key_client.search_videos("q")
    assert len(key_session.calls) == 1
    assert key_sleeps == []


def test_redaction_helpers_remove_plain_url_encoded_and_repr_keys():
    from discovery.redaction import redact_text

    key = "abc+def/123&xyz"
    samples = [
        f"https://www.googleapis.com/youtube/v3/search?key={key}&q=cats",
        f"https://www.googleapis.com/youtube/v3/search?key={key.replace('+', '%2B').replace('/', '%2F').replace('&', '%26')}&q=cats",
        f"{{'key': '{key}', 'q': 'cats'}}",
    ]
    for sample in samples:
        redacted = redact_text(sample, key)
        assert key not in redacted
        assert "***" in redacted
    assert redact_text("key=anything&q=1") == "key=***&q=1"


def test_base_youtube_api_error_defaults_are_non_retryable():
    error = YouTubeAPIError("plain error")
    assert error.retryable is False and error.fatal is False
    assert error.category == "api_error"
