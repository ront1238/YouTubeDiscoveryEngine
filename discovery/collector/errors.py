from __future__ import annotations

from collections.abc import Sequence

QUOTA_REASONS = frozenset(
    {"quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg"}
)
AUTH_REASONS = frozenset(
    {
        "keyInvalid",
        "authError",
        "accountDelegationForbidden",
        "ipRefererBlocked",
        "accessNotConfigured",
        "originNotAllowed",
        "developerKeyInvalid",
    }
)


class YouTubeAPIError(RuntimeError):
    """Base class for classified YouTube Data API errors."""

    retryable: bool = False
    fatal: bool = False
    category: str = "api_error"

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        reasons: Sequence[str] = (),
        method: str | None = None,
        category: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reasons = tuple(reasons)
        self.method = method
        if category is not None:
            self.category = category


class QuotaExceededError(YouTubeAPIError):
    """YouTube quotaExceeded or the local pre-request quota guard."""

    retryable = False
    fatal = True
    category = "quota_exceeded"


class AuthenticationError(YouTubeAPIError):
    """Invalid API key, disabled API, referrer/IP restriction or auth failure."""

    retryable = False
    fatal = True
    category = "authentication"


class RateLimitError(YouTubeAPIError):
    """HTTP 429 or rateLimitExceeded/userRateLimitExceeded; retryable."""

    retryable = True
    fatal = False
    category = "rate_limit"


class TransientAPIError(YouTubeAPIError):
    """Network error, timeout, malformed response or HTTP 5xx; retryable."""

    retryable = True
    fatal = False
    category = "transient"


class InvalidRequestError(YouTubeAPIError):
    """Permanent API error such as 400 invalid parameter or 404 not found."""

    retryable = False
    fatal = False
    category = "invalid_request"
