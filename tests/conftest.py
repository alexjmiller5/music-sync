import gzip
from functools import partial

import pytest
from cryptography.fernet import Fernet

from core.config import Settings


@pytest.fixture
def settings():
    return Settings(
        spotify_client_id="cid",
        spotify_client_secret="csec",
        spotify_refresh_token="rtok",
        soma_hub_url="https://hub.test",
        soma_hub_token="hubtok",
        r2_account_id="acct",
        r2_bucket="bucket",
        r2_api_token="r2tok",
        r2_access_key_id="r2-key-id",
        # Workspace secrets are encrypted at rest; each test gets a fresh key.
        workspace_secret_key=Fernet.generate_key().decode(),
    )


@pytest.fixture(autouse=True)
def fixed_gzip_time(monkeypatch):
    """A gzip header holds the second it was written, which would fail byte comparisons at random."""
    monkeypatch.setattr(gzip, "compress", partial(gzip.compress, mtime=0))


@pytest.fixture(autouse=True)
def recovery_bucket(request, monkeypatch):
    """An empty in-memory recovery bucket for every object a test does not fake itself."""
    from core import archive
    from tests.gate_store import GateStore

    if request.module.__name__.endswith("test_archive"):
        return None  # exercises the real client
    store = GateStore()
    monkeypatch.setattr(archive, "_shared", lambda settings: store)
    return store


@pytest.fixture(autouse=True)
def no_external_sockets(monkeypatch):
    """Real services are never test dependencies; OAuth callback loopback is allowed."""
    import ipaddress
    import socket

    original = socket.socket.connect

    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            host = address[0]
            assert host == "localhost" or ipaddress.ip_address(host).is_loopback, (
                "external socket blocked"
            )
        return original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture(autouse=True)
def no_leftover_alert_notes():
    """Alert notes are process-wide; each test starts with none."""
    from core import alerts

    alerts._noted.clear()
