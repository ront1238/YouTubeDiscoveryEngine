from __future__ import annotations

import pytest
import requests

from discovery.monitoring import (
    TelegramAPIError,
    TelegramBotClient,
    TelegramTransportError,
    parse_command,
    redact_telegram_text,
)

TOKEN = "123456789:AAverySecretTokenValue_12345"


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else str(body)

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []
        self.closed = False

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        item = self.results.pop(0) if self.results else FakeResponse(200, {"ok": True, "result": {}})
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


def test_telegram_client_uses_long_polling_and_official_methods():
    session = FakeSession(
        [
            FakeResponse(200, {"ok": True, "result": {"id": 1, "username": "my_bot"}}),
            FakeResponse(
                200,
                {
                    "ok": True,
                    "result": [
                        {"update_id": 7, "message": {"chat": {"id": 99}, "text": "/start"}}
                    ],
                },
            ),
            FakeResponse(200, {"ok": True, "result": {"message_id": 42}}),
        ]
    )
    client = TelegramBotClient(TOKEN, timeout=20, session=session)
    assert TOKEN not in repr(client)
    assert client.get_me()["username"] == "my_bot"
    updates = client.get_updates(offset=7, timeout=25)
    assert updates[0]["update_id"] == 7
    assert session.calls[0]["url"] == f"https://api.telegram.org/bot{TOKEN}/getMe"
    assert session.calls[1]["url"] == f"https://api.telegram.org/bot{TOKEN}/getUpdates"
    assert session.calls[1]["json"] == {
        "timeout": 25,
        "allowed_updates": ["message"],
        "offset": 7,
    }
    assert session.calls[1]["timeout"] == 50.0
    sent = client.send_message(99, "hello")
    assert sent["message_id"] == 42
    assert session.calls[2]["json"] == {
        "chat_id": 99,
        "text": "hello",
        "disable_web_page_preview": True,
    }
    client.close()
    assert session.closed is False  # injected sessions remain caller-owned


def test_telegram_client_sends_html_parse_mode_when_requested():
    session = FakeSession(
        [FakeResponse(200, {"ok": True, "result": {"message_id": 7}})]
    )
    client = TelegramBotClient(TOKEN, session=session)
    try:
        client.send_message(99, "<b>alert</b>", parse_mode="HTML")
        assert session.calls[0]["json"] == {
            "chat_id": 99,
            "text": "<b>alert</b>",
            "disable_web_page_preview": True,
            "parse_mode": "HTML",
        }
    finally:
        client.close()


def test_telegram_client_classifies_errors_and_redacts_token():
    session = FakeSession(
        [
            requests.exceptions.ConnectionError(
                f"failed https://api.telegram.org/bot{TOKEN}/getMe?x=1"
            ),
            FakeResponse(
                401,
                {
                    "ok": False,
                    "error_code": 401,
                    "description": f"Unauthorized token {TOKEN}",
                },
            ),
            FakeResponse(
                429,
                {
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 7},
                },
            ),
            FakeResponse(503, {"ok": False, "error_code": 503, "description": "down"}),
            FakeResponse(200, None, text=f"not json {TOKEN}"),
            FakeResponse(200, {"ok": True, "result": "unexpected"}),
        ]
    )
    client = TelegramBotClient(TOKEN, session=session)
    with pytest.raises(TelegramTransportError) as exc:
        client.get_me()
    assert exc.value.retryable is True
    assert TOKEN not in str(exc.value)
    assert "bot***" in str(exc.value)

    with pytest.raises(TelegramAPIError) as exc:
        client.get_me()
    assert exc.value.error_code == 401
    assert exc.value.retryable is False
    assert TOKEN not in str(exc.value)

    with pytest.raises(TelegramAPIError) as exc:
        client.send_message(1, "x")
    assert exc.value.retryable is True
    assert exc.value.retry_after == 7

    with pytest.raises(TelegramAPIError) as exc:
        client.get_me()
    assert exc.value.status_code == 503
    assert exc.value.retryable is True

    with pytest.raises(TelegramTransportError) as exc:
        client.get_me()
    assert TOKEN not in str(exc.value)
    assert "malformed response" in str(exc.value)

    with pytest.raises(TelegramAPIError, match="unexpected result"):
        client.get_updates()


def test_redact_telegram_text_and_parse_command():
    text = f"url=https://api.telegram.org/bot{TOKEN}/sendMessage token={TOKEN}"
    redacted = redact_telegram_text(text, TOKEN)
    assert TOKEN not in redacted
    assert redacted.count("***") >= 2
    assert "123456789:AAvery" not in redacted
    assert parse_command("/start") == ("/start", [])
    assert parse_command("/status@my_bot extra") == ("/status", ["extra"])
    assert parse_command(" обычный текст") is None
    assert parse_command("/") is None
    assert parse_command(None) is None
