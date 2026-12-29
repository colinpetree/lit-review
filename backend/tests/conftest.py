"""Shared fixtures. Two of them are autouse safety nets, so no test can touch
the real database or saved API keys, or reach the network, even by mistake."""

import ipaddress
import json
import socket

import pytest

import credentials
import db
import llm

# The secret every test's copy of the app is configured with.
TEST_TOKEN = "test-secret-" + "x" * 40


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    """Point the database and the credential store at a temp dir."""
    config_dir = tmp_path / "config"
    monkeypatch.setattr(credentials, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(credentials, "KEY_FILE", config_dir / "credentials.key")
    monkeypatch.setattr(credentials, "STORE_FILE", config_dir / "credentials.enc")
    monkeypatch.setattr(credentials, "LOCK_FILE", config_dir / "credentials.lock")
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "data" / "lit_review.db")
    # A key in the developer's shell must not leak into a test.
    for name in ("ANTHROPIC", "OPENAI", "GEMINI", "OPENALEX", "ELSEVIER", "SPRINGERNATURE", "SEMANTICSCHOLAR"):
        monkeypatch.delenv(f"{name}_API_KEY", raising=False)
    return tmp_path


def _is_local(host):
    if host is None or host == "":
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


@pytest.fixture(autouse=True)
def empty_search_cache():
    """Searches the app kept for a retry must not carry over from one test to the next."""
    import app as app_module

    app_module._SEARCH_CACHE.clear()
    yield
    app_module._SEARCH_CACHE.clear()


@pytest.fixture(autouse=True)
def jobs_can_run():
    """The "stop every job" switch (jobs.stop sets it, as quitting the app does) must not carry
    over: a job queued in a later test would end at once as "closed before this finished"."""
    import jobs

    jobs._stop_all.clear()
    yield
    jobs._stop_all.clear()


@pytest.fixture(autouse=True)
def no_retry_waits(monkeypatch):
    """A page that failed for a passing reason is asked again at once, so a test of that
    does not sit through the real waits."""
    import source_http

    monkeypatch.setattr(source_http, "PAGE_RETRY_SECONDS", 0)


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    """Fail any attempt to reach somewhere other than this machine: connecting
    (blocking or not), sending a UDP datagram, or looking up a hostname. This
    catches the provider SDKs too (they use httpx2, not requests). Looking up the
    name is blocked as well, so a test fails the same way with or without
    internet access."""
    real = {
        "connect": socket.socket.connect,
        "connect_ex": socket.socket.connect_ex,
        "sendto": socket.socket.sendto,
        "getaddrinfo": socket.getaddrinfo,
    }

    def refuse(what, target):
        raise RuntimeError(f"Test tried to reach the network ({what}: {target!r})")

    def connect(self, address):
        if not _is_local(address[0] if isinstance(address, tuple) else address):
            refuse("connect", address)
        return real["connect"](self, address)

    def connect_ex(self, address):
        if not _is_local(address[0] if isinstance(address, tuple) else address):
            refuse("connect_ex", address)
        return real["connect_ex"](self, address)

    def sendto(self, data, *args):
        address = args[-1]
        if not _is_local(address[0] if isinstance(address, tuple) else address):
            refuse("sendto", address)
        return real["sendto"](self, data, *args)

    def getaddrinfo(host, *args, **kwargs):
        if not _is_local(host):
            refuse("DNS lookup", host)
        return real["getaddrinfo"](host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture(autouse=True)
def session_token(monkeypatch):
    """The API refuses everything without its secret (see require_session), so
    every test runs with one configured; `client` below presents it."""
    import app as app_module

    monkeypatch.setitem(app_module.app.config, "ACCESS_TOKEN", TEST_TOKEN)
    return TEST_TOKEN


@pytest.fixture
def client(monkeypatch):
    """A Flask test client that sends the Host the real app is served on and the
    secret as an Authorization header, as the page the app opens does."""
    import app as app_module
    from flask.testing import FlaskClient

    class LocalClient(FlaskClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {TEST_TOKEN}"

        def open(self, *args, **kwargs):
            kwargs.setdefault("base_url", f"http://127.0.0.1:{app_module.PORT}")
            return super().open(*args, **kwargs)

    monkeypatch.setattr(app_module.app, "test_client_class", LocalClient)
    return app_module.app.test_client()


@pytest.fixture
def fake_llm(monkeypatch):
    """Replace the provider call. `respond(system, user, schema)` returns the
    parsed JSON the model would have produced. Every call is recorded in
    `fake.calls`. A streamed call is given that JSON's text in `fake.pieces` pieces first."""

    class Fake:
        def __init__(self):
            self.calls = []
            self.respond = lambda system, user, schema: {}
            self.input_tokens = 100
            self.output_tokens = 50
            self.pieces = 10

    fake = Fake()

    def complete(ai_api, model, system, user, schema, max_tokens, on_text=None):
        fake.calls.append({"ai_api": ai_api, "model": model, "system": system, "user": user, "schema": schema})
        parsed = fake.respond(system, user, schema)
        if on_text:
            text = json.dumps(parsed)
            for n in range(1, fake.pieces + 1):
                on_text(text[: len(text) * n // fake.pieces])
        return parsed, llm.Usage(fake.input_tokens, fake.output_tokens, model=model, provider=ai_api)

    monkeypatch.setattr(llm, "_complete_json", complete)
    return fake
