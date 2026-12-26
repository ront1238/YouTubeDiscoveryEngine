from __future__ import annotations

import re
from urllib.parse import quote

_KEY_QUERY_RE = re.compile(r"(?i)(key=)[^&\s'\"<>]+")


def redact_text(text: object, api_key: object = None) -> str:
    """Remove API keys from arbitrary text, including exception URLs."""

    result = str(text)
    if isinstance(api_key, str) and api_key:
        result = result.replace(api_key, "***")
        encoded = quote(api_key, safe="")
        if encoded != api_key:
            result = result.replace(encoded, "***")
    return _KEY_QUERY_RE.sub(r"\1***", result)


def safe_error_message(
    exc: BaseException, api_key: object = None, *, max_length: int = 2000
) -> str:
    """Format an exception for CLI/storage without ever embedding an API key."""

    detail = str(exc)
    message = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    return redact_text(message, api_key)[:max_length]
