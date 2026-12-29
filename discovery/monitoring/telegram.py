from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import quote, unquote, urlsplit

import requests

from discovery.monitoring.config import normalize_telegram_proxy_url

DEFAULT_TELEGRAM_BASE_URL = "https://api.telegram.org"
_BOT_PATH_RE = re.compile(r"(?i)(/bot)[^/\s]+")
_TOKEN_RE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{10,}\b")


def _proxy_redaction_variants(proxy_url: str | None) -> list[str]:
    if not proxy_url:
        return []
    raw = proxy_url.strip()
    if not raw:
        return []
    variants: set[str] = {raw}
    encoded = quote(raw, safe="")
    if encoded != raw:
        variants.add(encoded)
    try:
        parsed = urlsplit(raw)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.netloc:
            variants.add(parsed.netloc)
        if parsed.hostname:
            variants.add(parsed.hostname)
            if parsed.port is not None:
                variants.add(f"{parsed.hostname}:{parsed.port}")
        for component in (parsed.username, parsed.password):
            if component:
                variants.add(component)
                decoded = unquote(component)
                if decoded:
                    variants.add(decoded)
                    variants.add(quote(decoded, safe=""))
    return sorted(
        (item for item in variants if item),
        key=len,
        reverse=True,
    )


def redact_telegram_text(
    text: object, token: str | None = None, proxy_url: str | None = None
) -> str:
    """Remove Telegram token and proxy URL/credentials from messages/URLs."""

    result = str(text)
    for secret in _proxy_redaction_variants(proxy_url):
        result = result.replace(secret, "***")
    if token:
        result = result.replace(token, "***")
        encoded = quote(token, safe="")
        if encoded != token:
            result = result.replace(encoded, "***")
    result = _BOT_PATH_RE.sub(r"\1***", result)
    result = _TOKEN_RE.sub("***", result)
    return result


def safe_telegram_error(
    exc: BaseException, token: str | None = None, proxy_url: str | None = None
) -> str:
    detail = str(exc)
    message = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    return redact_telegram_text(message, token, proxy_url)[:2000]


class TelegramError(RuntimeError):
    """Base error for Telegram Bot API interactions with sanitized text."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.retryable = bool(retryable)
        self.retry_after = retry_after


class TelegramAPIError(TelegramError):
    """Telegram returned ok=false or a non-2xx HTTP status."""


class TelegramTransportError(TelegramError):
    """Network error, timeout or invalid response before a confirmed API result."""


class TelegramBotClient:
    """Thin official Telegram Bot API client using JSON over HTTPS.

    Binary API key/token is kept private; repr, exceptions and helper messages
    never include it. Long polling is performed by ``get_updates``.
    """

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_TELEGRAM_BASE_URL,
        timeout: float = 20.0,
        proxy_url: str | None = None,
        session: object | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Telegram bot token must be a non-empty string")
        if timeout <= 0:
            raise ValueError("Telegram timeout must be positive")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("Telegram base_url must not be empty")
        self._token = token.strip()
        self._proxy_url = normalize_telegram_proxy_url(proxy_url)
        self.base_url = base_url.strip().rstrip("/")
        self.timeout = float(timeout)
        self._owns_session = session is None
        self.session = session if session is not None else requests.Session()
        self._sleep = sleep
        self._configure_proxy()

    def _configure_proxy(self) -> None:
        """Attach the proxy to the single shared Telegram session/transport."""
        if not self._proxy_url:
            return
        proxies = getattr(self.session, "proxies", None)
        if isinstance(proxies, dict):
            proxies.update({"http": self._proxy_url, "https": self._proxy_url})
        else:
            try:
                setattr(self.session, "proxies", {"http": self._proxy_url, "https": self._proxy_url})
            except Exception:
                pass
        # An explicit Telegram proxy must not be overridden by ambient proxy env vars.
        try:
            setattr(self.session, "trust_env", False)
        except Exception:
            pass

    def __repr__(self) -> str:
        proxy = "configured" if self._proxy_url else "direct"
        return f"TelegramBotClient(base_url={self.base_url!r}, token='***', proxy={proxy!r})"

    def __enter__(self) -> TelegramBotClient:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_session and hasattr(self.session, "close"):
            self.session.close()

    def _redact(self, value: object) -> str:
        return redact_telegram_text(value, self._token, self._proxy_url)

    def _safe_failure(self, exc: BaseException) -> str:
        return safe_telegram_error(exc, self._token, self._proxy_url)

    def _url(self, method: str) -> str:
        return f"{self.base_url}/bot{self._token}/{method}"

    @staticmethod
    def _response_status(response: object) -> int:
        try:
            return int(getattr(response, "status_code", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _response_json(response: object) -> object | None:
        try:
            return response.json()  # type: ignore[attr-defined]
        except (TypeError, ValueError):
            return None

    def _request(
        self,
        method: str,
        payload: dict[str, object],
        *,
        request_timeout: float | None = None,
    ) -> object:
        timeout = self.timeout if request_timeout is None else float(request_timeout)
        try:
            response = self.session.post(self._url(method), json=payload, timeout=timeout)  # type: ignore[attr-defined]
        except requests.RequestException as exc:
            raise TelegramTransportError(
                f"Telegram {method} network error: {self._safe_failure(exc)}",
                retryable=True,
            ) from None
        except OSError as exc:
            raise TelegramTransportError(
                f"Telegram {method} network error: {self._safe_failure(exc)}",
                retryable=True,
            ) from None

        status = self._response_status(response)
        body = self._response_json(response)
        if not isinstance(body, dict):
            error_text = self._redact(
                getattr(response, "text", "") or "invalid JSON response"
            )[:500]
            raise TelegramTransportError(
                f"Telegram {method} returned a malformed response"
                + (f" (HTTP {status})" if status else "")
                + f": {error_text}",
                status_code=status or None,
                retryable=True,
            )

        if status >= 400 or body.get("ok") is not True:
            error_code = body.get("error_code")
            try:
                numeric_code = int(error_code) if error_code is not None else status
            except (TypeError, ValueError):
                numeric_code = status
            description = self._redact(body.get("description") or f"HTTP {status}")[:1000]
            parameters = body.get("parameters")
            retry_after: float | None = None
            if isinstance(parameters, dict) and parameters.get("retry_after") is not None:
                try:
                    retry_after = float(parameters["retry_after"])
                except (TypeError, ValueError):
                    retry_after = None
            retryable = numeric_code == 429 or numeric_code >= 500 or status == 429 or status >= 500
            raise TelegramAPIError(
                f"Telegram {method} error {numeric_code}: {description}",
                status_code=status or None,
                error_code=numeric_code or None,
                retryable=retryable,
                retry_after=retry_after,
            )
        return body.get("result")

    def get_me(self) -> dict[str, object]:
        result = self._request("getMe", {})
        if not isinstance(result, dict):
            raise TelegramAPIError("Telegram getMe returned an unexpected result")
        return result

    def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 25,
        allowed_updates: tuple[str, ...] = ("message",),
    ) -> list[dict[str, object]]:
        payload: dict[str, object] = {
            "timeout": max(0, int(timeout)),
            "allowed_updates": list(allowed_updates),
        }
        if offset is not None:
            payload["offset"] = int(offset)
        request_timeout = self.timeout + max(0, int(timeout)) + 5.0
        result = self._request("getUpdates", payload, request_timeout=request_timeout)
        if not isinstance(result, list):
            raise TelegramAPIError("Telegram getUpdates returned an unexpected result")
        return [item for item in result if isinstance(item, dict)]

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        disable_web_page_preview: bool = True,
        parse_mode: str | None = None,
    ) -> dict[str, object]:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Telegram message text must not be empty")
        if len(text) > 4096:
            text = text[:4095] + "…"
        payload: dict[str, object] = {
            "chat_id": int(chat_id),
            "text": text,
            "disable_web_page_preview": bool(disable_web_page_preview),
        }
        if parse_mode is not None:
            payload["parse_mode"] = str(parse_mode)
        result = self._request("sendMessage", payload)
        if not isinstance(result, dict):
            raise TelegramAPIError("Telegram sendMessage returned an unexpected result")
        return result
