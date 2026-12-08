"""The local (stdio) server's sign-in.

PLAT-967: a stdio server without saved credentials keeps answering while the
device-code login waits, so get_fulcra_object() must never wait on the network
or on the user.

Credentials live in the file the ``fulcra`` CLI uses, here under a temporary
XDG_CONFIG_HOME; refreshes go through fulcra-api's CredentialsFile.
"""

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastmcp.exceptions import ToolError
from fulcra_api.credentials import FulcraCredentials
from fulcra_api.oidc import FulcraOIDCProvider, FulcraReauthRequired

from fulcra_mcp import credentials
from fulcra_mcp.settings import settings

# Far below any wait the implementation could reasonably want; the old code
# waited up to 30 seconds here.
FAST = 1.0


def fresh_creds() -> FulcraCredentials:
    return FulcraCredentials(
        access_token="fake-token",
        access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
        refresh_token="fake-refresh",
    )


class FakeOidc:
    def __init__(self, flow):
        self._flow = flow

    def authorize_via_device_flow(self, prompt_callback):
        return self._flow(prompt_callback)


@pytest.fixture
def store(tmp_path, monkeypatch):
    """The credentials file, empty, under a temporary config directory."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(settings, "fulcra_environment", "stdio")
    return credentials.credentials_store()


@pytest.fixture
def login(store, monkeypatch):
    """Stdio mode with no saved credentials and a scripted device flow.

    Set ``login.flow`` to a function taking the prompt callback and returning
    credentials (or raising). ``login.started`` counts logins begun. Clients on
    stored credentials are real.
    """

    class Login:
        flow = None
        started = 0

    state = Login()
    real_api = credentials.FulcraAPI

    class FakeLoginAPI:
        def __init__(self):
            state.started += 1
            self.oidc = FakeOidc(lambda cb: state.flow(cb))

    def api(**kwargs):
        if "credentials" in kwargs:
            return real_api(**kwargs)
        return FakeLoginAPI()

    monkeypatch.setattr(credentials, "_login_thread", None)
    monkeypatch.setattr(credentials, "_login_prompt", None)
    monkeypatch.setattr(credentials, "_login_error", None)
    monkeypatch.setattr(credentials, "FulcraAPI", api)
    monkeypatch.setattr(credentials.webbrowser, "open_new_tab", lambda uri: True)
    return state


def call() -> str:
    """Call get_fulcra_object(), which must raise; return the message and
    check that it came back promptly."""
    began = time.monotonic()
    with pytest.raises(ToolError) as err:
        credentials.get_fulcra_object()
    assert time.monotonic() - began < FAST
    return str(err.value)


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting for the login thread"
        time.sleep(0.005)


async def test_event_loop_stays_responsive_while_device_code_is_fetched(login):
    # The device-code request is stalled: no prompt has been produced yet.
    release = threading.Event()
    def flow(prompt):
        release.wait(10)

    login.flow = flow

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        began = time.monotonic()
        with pytest.raises(ToolError, match="starting"):
            credentials.get_fulcra_object()
        assert time.monotonic() - began < FAST
        await asyncio.sleep(0.1)
        assert ticks > 0
    finally:
        task.cancel()
        release.set()
        wait_for(lambda: credentials._login_thread is None)


def test_pending_login_reports_url_and_code_and_is_reused(login):
    release = threading.Event()

    def flow(prompt):
        prompt("device-code", "https://auth.example/activate", "ABCD-EFGH")
        release.wait(10)
        return fresh_creds()

    login.flow = flow
    try:
        # The first call may land before the worker has the code.
        wait_for(lambda: "ABCD-EFGH" in _message_or_empty())
        message = call()
        assert "https://auth.example/activate" in message
        assert "ABCD-EFGH" in message
        assert login.started == 1
    finally:
        release.set()
        wait_for(lambda: credentials._login_thread is None)


def _message_or_empty() -> str:
    try:
        credentials.get_fulcra_object()
    except ToolError as exc:
        return str(exc)
    return ""


def test_completed_login_is_saved_and_used(login, store):
    login.flow = lambda prompt: fresh_creds()

    _message_or_empty()
    wait_for(lambda: credentials._login_thread is None)

    assert store.load().access_token == "fake-token"
    assert credentials.get_fulcra_object().fulcra_credentials.access_token == "fake-token"
    assert login.started == 1


def test_failed_login_reports_the_failure_without_waiting(login):
    def flow(prompt):
        raise RuntimeError("auth server unreachable")

    login.flow = flow

    _message_or_empty()
    wait_for(lambda: credentials._login_thread is None)

    message = call()
    assert "auth server unreachable" in message
    assert "starting" not in message


def test_expired_login_reports_failure_then_starts_over(login):
    login.flow = lambda prompt: None  # device code expired or was denied

    _message_or_empty()
    wait_for(lambda: credentials._login_thread is None)

    assert "expired" in call()
    assert login.started == 1

    # The failure was reported once; the next call begins a new login.
    call()
    assert login.started == 2
    wait_for(lambda: credentials._login_thread is None)


def expired_creds() -> FulcraCredentials:
    return FulcraCredentials(
        access_token="old",
        access_token_expiration=datetime.now(UTC) - timedelta(minutes=1),
        refresh_token="r1",
    )


def test_an_expiring_token_is_refreshed_and_saved_for_the_cli(store, monkeypatch):
    store.save(expired_creds())
    refreshed = FulcraCredentials(
        access_token="new",
        access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
        refresh_token="r2",
    )
    monkeypatch.setattr(FulcraOIDCProvider, "refresh_credentials", lambda self, creds: refreshed)

    api = credentials.get_fulcra_object()

    assert api.fulcra_credentials.access_token == "new"
    saved = store.load()
    assert (saved.access_token, saved.refresh_token) == ("new", "r2")


def test_a_rejected_refresh_token_starts_a_new_login(login, store, monkeypatch):
    store.save(expired_creds())

    def rejected(self, creds):
        raise FulcraReauthRequired("refresh token revoked")

    monkeypatch.setattr(FulcraOIDCProvider, "refresh_credentials", rejected)
    release = threading.Event()
    login.flow = lambda prompt: release.wait(10) and None
    try:
        assert "starting" in call()
        assert login.started == 1
    finally:
        release.set()
        wait_for(lambda: credentials._login_thread is None)


def test_concurrent_tool_calls_spend_the_refresh_token_once(store, monkeypatch):
    """Tool calls run in worker threads at once; with refresh-token rotation,
    spending the same refresh token twice makes Auth0 revoke the session. The
    credentials file's lock lets one thread refresh while the others wait and
    then reuse what it saved."""
    store.save(expired_creds())
    spent = []

    def refresh(self, creds):
        spent.append(creds.refresh_token)
        time.sleep(0.05)  # long enough for the other threads to arrive
        return FulcraCredentials(
            access_token="new",
            access_token_expiration=datetime.now(UTC) + timedelta(hours=1),
            refresh_token="r2",
        )

    monkeypatch.setattr(FulcraOIDCProvider, "refresh_credentials", refresh)
    barrier = threading.Barrier(4, timeout=5)
    tokens = []

    def tool_call():
        barrier.wait()
        tokens.append(credentials.get_fulcra_object().fulcra_credentials.access_token)

    workers = [threading.Thread(target=tool_call) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert spent == ["r1"]
    assert tokens == ["new"] * 4

