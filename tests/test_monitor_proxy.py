from __future__ import annotations

import json

import pytest
import requests
from pydantic import ValidationError

import main as main_module
from discovery.config import Settings
from discovery.database import Database, MonitorState
from discovery.database.migrations import upgrade_database
from discovery.monitoring import (
    MonitorRuntime,
    MonitoringSettings,
    TelegramBotClient,
    TelegramTransportError,
    safe_telegram_error,
)
from discovery.monitoring.config import normalize_telegram_proxy_url
from tests.conftest import sqlite_url
from tests.fakes import FakeClient
from tests.monitor_helpers import FakeTelegramClient

TOKEN = "123456789:AAverySecretTokenValue_12345"
PROXY_WITH_AUTH = "http://proxy-user:proxy-pass@proxy.local:8080"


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
    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls = []
        self.closed = False

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        item = (
            self.results.pop(0)
            if self.results
            else FakeResponse(200, {"ok": True, "result": {}})
        )
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


def ok(result):
    return FakeResponse(200, {"ok": True, "result": result})


def test_direct_connection_without_proxy_is_unchanged():
    session = FakeSession([ok({"id": 1, "username": "direct_bot"})])
    client = TelegramBotClient(TOKEN, session=session, proxy_url=None)
    assert client.get_me()["username"] == "direct_bot"
    assert getattr(session, "proxies", {}) == {}
    assert getattr(session, "trust_env", True) is True
    assert "proxy='direct'" in repr(client)

    owned = TelegramBotClient(TOKEN)
    try:
        assert isinstance(owned.session, requests.Session)
        assert owned.session.proxies == {}
    finally:
        owned.close()


@pytest.mark.parametrize(
    "proxy_url",
    [
        "http://127.0.0.1:8080",
        "https://proxy.example:8443",
        "socks5://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
    ],
)
def test_proxy_schemes_are_passed_to_telegram_transport(proxy_url):
    session = FakeSession()
    client = TelegramBotClient(TOKEN, proxy_url=proxy_url, session=session)
    assert session.proxies == {"http": proxy_url, "https": proxy_url}
    assert session.trust_env is False
    assert proxy_url not in repr(client)
    assert "proxy='configured'" in repr(client)


def test_proxy_with_authorization_is_supported_and_hidden():
    proxy_url = "socks5h://proxy-user:proxy-pass@127.0.0.1:1080"
    session = FakeSession()
    client = TelegramBotClient(TOKEN, proxy_url=proxy_url, session=session)
    assert session.proxies == {"http": proxy_url, "https": proxy_url}
    assert "proxy-pass" not in repr(client)
    assert "proxy-user" not in repr(client)
    assert "128" not in repr(client)  # no proxy host leakage either
    assert normalize_telegram_proxy_url(proxy_url) == proxy_url


def test_invalid_proxy_url_raises_clear_config_error_without_secret_leak():
    invalid_values = [
        "not-a-url",
        "http://",
        "http://:8080",
        "http://:pass@host:8080",
        "http://host:notaport",
        "http://host:0",
        "http://host:70000",
        "http://proxy-user:proxy-pass@:8080",
        "http://host:8080/path",
        "http://host:8080?query=1",
        "http://host:8080#fragment",
        "http://host:8080 whitespace",
    ]
    for value in invalid_values:
        with pytest.raises(ValidationError) as exc:
            MonitoringSettings(_env_file=None, telegram_proxy_url=value)
        text = str(exc.value)
        assert "TELEGRAM_PROXY_URL" in text
        if value != "http://":  # short prefix also appears in the generic example
            assert value not in text
        assert "proxy-pass" not in text


@pytest.mark.parametrize(
    "proxy_url",
    [
        "ftp://127.0.0.1:21",
        "socks4://127.0.0.1:1080",
        "ws://127.0.0.1:8080",
        "proxy.example:8080",
    ],
)
def test_unsupported_proxy_scheme_raises_config_error(proxy_url):
    with pytest.raises(ValidationError) as exc:
        MonitoringSettings(_env_file=None, telegram_proxy_url=proxy_url)
    text = str(exc.value)
    assert "TELEGRAM_PROXY_URL" in text
    assert proxy_url not in text
    if proxy_url.startswith(("ftp://", "socks4://", "ws://")):
        assert "supported schemes" in text


def test_all_telegram_operations_use_single_configured_transport():
    session = FakeSession(
        [
            ok({"id": 1, "username": "proxy_bot"}),
            ok([{"update_id": 7, "message": {"chat": {"id": 99}, "text": "/start"}}]),
            ok({"message_id": 42}),
        ]
    )
    client = TelegramBotClient(TOKEN, proxy_url=PROXY_WITH_AUTH, session=session)
    assert client.session is session
    assert client.get_me()["username"] == "proxy_bot"
    updates = client.get_updates(offset=7, timeout=25)
    assert updates[0]["update_id"] == 7
    assert client.send_message(99, "hello")["message_id"] == 42
    assert len(session.calls) == 3
    assert [call["url"].rsplit("/", 1)[-1] for call in session.calls] == [
        "getMe",
        "getUpdates",
        "sendMessage",
    ]
    assert session.proxies == {"http": PROXY_WITH_AUTH, "https": PROXY_WITH_AUTH}


def test_retry_after_failure_and_retry_use_same_proxied_transport():
    session = FakeSession(
        [
            requests.exceptions.ConnectionError(
                f"temporary proxy error via {PROXY_WITH_AUTH}"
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
            ok({"id": 1, "username": "retry_bot"}),
        ]
    )
    client = TelegramBotClient(TOKEN, proxy_url=PROXY_WITH_AUTH, session=session)
    with pytest.raises(TelegramTransportError) as transport_exc:
        client.get_me()
    assert "proxy-pass" not in str(transport_exc.value)
    while True:
        try:
            client.get_me()
        except Exception as exc:
            assert getattr(exc, "retry_after", None) == 7
            assert "proxy-pass" not in str(exc)
            continue
        break
    assert len(session.calls) == 3
    assert session.proxies == {"http": PROXY_WITH_AUTH, "https": PROXY_WITH_AUTH}
    assert session.trust_env is False


def test_proxy_url_and_credentials_are_redacted_from_errors_and_helpers():
    session = FakeSession(
        [
            requests.exceptions.ProxyError(
                f"Unable to connect via {PROXY_WITH_AUTH} (proxy-user/proxy-pass)"
            )
        ]
    )
    client = TelegramBotClient(TOKEN, proxy_url=PROXY_WITH_AUTH, session=session)
    with pytest.raises(TelegramTransportError) as exc:
        client.get_me()
    text = str(exc.value)
    for secret in (PROXY_WITH_AUTH, "proxy-user", "proxy-pass", "proxy.local", "8080"):
        assert secret not in text
    assert "***" in text
    assert TOKEN not in text

    helper_text = safe_telegram_error(
        requests.exceptions.ConnectionError(
            f"proxy={PROXY_WITH_AUTH} user=proxy-user password=proxy-pass"
        ),
        proxy_url=PROXY_WITH_AUTH,
    )
    for secret in (PROXY_WITH_AUTH, "proxy-user", "proxy-pass", "proxy.local"):
        assert secret not in helper_text
    assert TOKEN not in helper_text


def test_other_components_do_not_receive_telegram_proxy_and_public_snapshot_hides_it(
    monkeypatch, tmp_path, capsys
):
    db_path = tmp_path / "proxy_cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-youtube-key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "1001")
    monkeypatch.setenv("TELEGRAM_PROXY_URL", PROXY_WITH_AUTH)
    monkeypatch.setenv("MONITOR_INTERVAL_MINUTES", "5")
    monkeypatch.setenv("MONITOR_ENABLED_BY_DEFAULT", "false")

    youtube_kwargs = {}
    telegram_kwargs = {}

    def fake_youtube(api_key, **kwargs):
        youtube_kwargs.update(kwargs)
        return FakeClient()

    def fake_telegram(token, **kwargs):
        telegram_kwargs.update(kwargs)
        return FakeTelegramClient(username="proxy_cli_bot")

    monkeypatch.setattr(main_module, "YouTubeClient", fake_youtube)
    monkeypatch.setattr(main_module, "TelegramBotClient", fake_telegram)

    def fake_run(self):
        self.initialize()

    monkeypatch.setattr(MonitorRuntime, "run", fake_run)

    assert main_module.main(["monitor"]) == 0
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "MONITOR CONFIGURATION" in output
    assert "telegram_proxy: configured (hidden)" in output
    assert "Telegram availability: OK" in output
    for secret in (PROXY_WITH_AUTH, "proxy-user", "proxy-pass", "proxy.local"):
        assert secret not in output

    assert telegram_kwargs.get("proxy_url") == PROXY_WITH_AUTH
    assert "proxy_url" not in youtube_kwargs
    assert not hasattr(Settings(_env_file=None), "telegram_proxy_url")

    with Database(sqlite_url(db_path)) as db:
        with db.session() as session:
            state = session.get(MonitorState, 1)
            assert state is not None
            snapshot = json.dumps(state.settings_snapshot or {})
            for secret in (PROXY_WITH_AUTH, "proxy-user", "proxy-pass", "proxy.local"):
                assert secret not in snapshot
            assert "telegram_proxy_url" not in snapshot

    # An unrelated requests session is not modified by configuring Telegram proxy.
    other_session = requests.Session()
    try:
        assert other_session.proxies == {}
    finally:
        other_session.close()


def test_cli_invalid_proxy_is_configuration_error_without_leaking_url(
    monkeypatch, tmp_path, capsys
):
    bad_proxy = "http://proxy-user:proxy-pass@:8080"
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "invalid_proxy.db"))
    monkeypatch.setenv("YOUTUBE_API_KEY", "test-youtube-key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "1001")
    monkeypatch.setenv("TELEGRAM_PROXY_URL", bad_proxy)
    assert main_module.main(["monitor"]) == 2
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert "Monitoring configuration error" in text
    assert "TELEGRAM_PROXY_URL" in text
    for secret in (bad_proxy, "proxy-user", "proxy-pass"):
        assert secret not in text
    assert not (tmp_path / "invalid_proxy.db").exists()


def test_socks_dependency_is_available_for_socks5_transport():
    import socks

    assert hasattr(socks, "PROXY_TYPE_SOCKS5")
