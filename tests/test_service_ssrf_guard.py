"""``/connect`` never opens a connection to a cloud-metadata host (#138).

The guard (``service/security.py`` ``_check_connect_target``) refuses a
cloud-metadata host or IP always, and in public mode a private or loopback IP
too. It never resolves a name (DNS rebinding, slow targets as a probe), so it
must recognise every *spelling* of an address the connection would reach
without DNS: the resolver reads decimal, hex, octal and short IPv4 forms
(``inet_aton``) and IPv4-mapped IPv6, and a final dot does not change a name.

Each case goes through the route, with a stand-in database client that records
the hosts it was asked to open: a refused target must answer 400 **and** never
reach the client. The policy tests that predate #138 are
``TestConnectSsrfGuard`` in ``tests/test_service_hardening.py``.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator, Sequence
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from arango_cypher.service import app, security
from tests.helpers.service_reload import patched_arango_client


class _RecordingClient:
    """Stands in for ``arango.ArangoClient(hosts=...)``: records the host, then
    fails the login in ``db()``, so a target the guard lets through ends as a
    400 "Connection failed" without any network traffic."""

    opened: list[str] = []

    def __init__(self, hosts: str | Sequence[str] = "http://127.0.0.1:8529", **_: Any) -> None:
        _RecordingClient.opened.append(hosts if isinstance(hosts, str) else ",".join(hosts))

    def db(self, name: str = "_system", username: str = "root", password: str = "", **_: Any) -> Any:
        raise ConnectionError("stand-in client: no network in tests")

    def close(self) -> None:
        pass


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.delenv("ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS", raising=False)
    _RecordingClient.opened = []
    # /connect reads ArangoClient off the parent package's ``service``
    # attribute, which a reload in another test file can leave pointing at
    # a different module object than sys.modules; patch both.
    with patched_arango_client(_RecordingClient):
        yield TestClient(app)


@pytest.fixture
def public_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "_PUBLIC_MODE", True)


def _connect(client: TestClient, url: str) -> Any:
    return client.post("/connect", json={"url": url, "database": "_system", "username": "u", "password": "p"})


#: Every spelling names a metadata service: AWS/Azure/OpenStack/DigitalOcean
#: (169.254.169.254), Alibaba (100.100.100.200), AWS over IPv6, GCP by name.
METADATA_URLS = [
    "http://169.254.169.254",
    "http://169.254.169.254:80/latest/meta-data/",
    "http://100.100.100.200",
    "http://[fd00:ec2::254]",
    "http://metadata.google.internal",
    "http://METADATA.GOOGLE.INTERNAL",
    "http://metadata.goog",
    "http://metadata",
    # Spellings the resolver reads as 169.254.169.254 without DNS.
    "http://2852039166",
    "http://0xA9FEA9FE",
    "http://0xa9.0xfe.0xa9.0xfe",
    "http://0251.0376.0251.0376",
    "http://169.254.43518",
    "http://[::ffff:169.254.169.254]",
    "http://[::ffff:a9fe:a9fe]",
    "http://1684301000",  # 100.100.100.200
    # A final dot names the same host.
    "http://metadata.google.internal.",
    "http://169.254.169.254.",
]


@pytest.mark.parametrize("url", METADATA_URLS)
def test_a_metadata_host_is_refused_in_any_spelling_and_never_contacted(client: TestClient, url: str) -> None:
    response = _connect(client, url)
    assert response.status_code == 400
    assert "metadata" in response.json()["detail"]
    assert _RecordingClient.opened == []


@pytest.mark.parametrize("url", METADATA_URLS[:3] + ["http://0xA9FEA9FE"])
def test_a_metadata_host_is_refused_in_public_mode_too(
    client: TestClient, public_mode: None, url: str
) -> None:
    response = _connect(client, url)
    assert response.status_code == 400
    assert "metadata" in response.json()["detail"]
    assert _RecordingClient.opened == []


PRIVATE_URLS = [
    "http://10.0.0.5:8529",
    "http://172.16.0.1",
    "http://192.168.1.10",
    "http://127.0.0.1:8529",
    "http://0.0.0.0",
    "http://[::1]",
    "http://[fe80::1]",
    "http://[fc00::1]",
    "http://169.254.1.1",  # link-local, not the metadata address
    # Spellings of 127.0.0.1 and 10.0.0.5.
    "http://2130706433",
    "http://0x7f000001",
    "http://127.1",
    "http://012.0.0.05",
    "http://[::ffff:127.0.0.1]",
    "http://127.0.0.1.",
]


@pytest.mark.parametrize("url", PRIVATE_URLS)
def test_a_private_address_is_refused_in_public_mode_in_any_spelling(
    client: TestClient, public_mode: None, url: str
) -> None:
    response = _connect(client, url)
    assert response.status_code == 400
    assert "private/loopback" in response.json()["detail"]
    assert _RecordingClient.opened == []


@pytest.mark.parametrize("url", ["http://10.0.0.5:8529", "http://127.0.0.1:8529", "http://2130706433"])
def test_outside_public_mode_a_private_address_is_allowed(client: TestClient, url: str) -> None:
    """Local and in-cluster deployments connect to private addresses."""
    response = _connect(client, url)
    assert response.status_code == 400
    assert response.json()["detail"].startswith("Connection failed")  # the stand-in, not the guard
    assert _RecordingClient.opened == [url]


@pytest.mark.parametrize(
    "url", ["https://db.example.com:8529", "http://deadbeef:8529", "http://arangodb.internal:8529"]
)
def test_a_host_name_is_allowed_even_in_public_mode(client: TestClient, public_mode: None, url: str) -> None:
    """``deadbeef`` looks hexadecimal but is no address: it is a name, and names pass."""
    response = _connect(client, url)
    assert response.json()["detail"].startswith("Connection failed")
    assert _RecordingClient.opened == [url]


def test_an_allowlisted_host_bypasses_the_guard(
    client: TestClient, public_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS", "10.0.0.5, Metadata")
    for url in ("http://10.0.0.5:8529", "http://metadata"):
        assert _connect(client, url).json()["detail"].startswith("Connection failed")
    assert _RecordingClient.opened == ["http://10.0.0.5:8529", "http://metadata"]


@pytest.mark.parametrize("url", ["http://", "http://:8529", "http://.", "http://..:8529"])
def test_a_url_without_a_host_is_refused(client: TestClient, url: str) -> None:
    response = _connect(client, url)
    assert response.status_code == 400
    assert response.json()["detail"] == "Connection URL is missing a host"
    assert _RecordingClient.opened == []


@pytest.mark.parametrize("url", ["169.254.169.254:8529", "2852039166:8529"])
def test_a_url_without_a_scheme_is_refused_before_the_guard(client: TestClient, url: str) -> None:
    """``ConnectRequest`` requires ``http://`` or ``https://`` (422)."""
    assert _connect(client, url).status_code == 422
    assert _RecordingClient.opened == []


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("169.254.169.254", "169.254.169.254"),
        ("2852039166", "169.254.169.254"),
        ("0xA9FEA9FE".lower(), "169.254.169.254"),
        ("0251.0376.0251.0376", "169.254.169.254"),
        ("169.254.43518", "169.254.169.254"),
        ("::ffff:169.254.169.254", "169.254.169.254"),
        ("fd00:ec2::254", "fd00:ec2::254"),
        ("db.example.com", None),
        ("deadbeef", None),
        ("999.1.1.1", None),  # numeric-looking, but no address inet_aton reads
        ("0x", None),
    ],
)
def test_literal_ip_reads_each_spelling(host: str, expected: str | None) -> None:
    ip = security._literal_ip(host)
    assert (str(ip) if ip is not None else None) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://db.example.com:8529",
        "http://metadata.google.internal",
        "http://2852039166",
        "http://0xA9FEA9FE",
        "http://deadbeef:8529",
    ],
)
def test_the_guard_never_resolves_a_name(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    def no_dns(*_: Any, **__: Any) -> Any:
        raise AssertionError("the SSRF guard must not resolve names")

    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        monkeypatch.setattr(socket, name, no_dns)
    try:
        security._check_connect_target(url)
    except HTTPException:
        pass
