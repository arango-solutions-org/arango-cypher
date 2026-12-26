"""Rate-limit keys, bucket memory and route coverage for the HTTP service.

``tests/test_service_middleware.py`` pins the bucket arithmetic and the
NL/compute separation. This file pins:

* what a bucket is keyed by: a live session (hashed), else the client's
  address, so a header value the caller makes up does not buy a new bucket;
* the login bucket on ``POST /connect``, keyed by address plus the account
  named in the request;
* that a bucket forgets idle keys without changing any answer;
* that every route is either rate-limited or on an explicit list of routes
  that are not, so a new route has to choose.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from arango_cypher import service as svc
from arango_cypher.service import _Session, _sessions


def _request(headers: dict[str, str] | None = None, host: str | None = "10.0.0.7") -> SimpleNamespace:
    # ``_client_key`` and ``_address_key`` read only ``headers`` and ``client``.
    return SimpleNamespace(headers=headers or {}, client=SimpleNamespace(host=host) if host else None)


def _live_session(token: str) -> _Session:
    sess = _Session.__new__(_Session)
    sess.token = token
    return sess


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    now = {"t": 10_000.0}
    monkeypatch.setattr(svc.time, "time", lambda: now["t"])
    return now


class TestClientKey:
    def test_made_up_tokens_share_the_address_bucket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Before: each new Authorization value was its own key, so a caller
        # sending a fresh value per request was never limited.
        monkeypatch.setattr(svc, "_compute_bucket", svc._TokenBucket(capacity=1))
        svc._check_compute_rate_limit(_request({"Authorization": "Bearer made-up-1"}))
        with pytest.raises(HTTPException) as exc:
            svc._check_compute_rate_limit(_request({"Authorization": "Bearer made-up-2"}))
        assert exc.value.status_code == 429
        with pytest.raises(HTTPException):
            svc._check_compute_rate_limit(_request({"X-Arango-Session": "made-up-3"}))

    def test_live_sessions_get_their_own_buckets(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(svc, "_compute_bucket", svc._TokenBucket(capacity=1))
        monkeypatch.setitem(_sessions, "alice-token", _live_session("alice-token"))
        monkeypatch.setitem(_sessions, "bob-token", _live_session("bob-token"))

        svc._check_compute_rate_limit(_request({"X-Arango-Session": "alice-token"}))
        # Same address, different live session: not limited by Alice's use.
        svc._check_compute_rate_limit(_request({"Authorization": "Bearer bob-token"}))
        # Nor is the address's own bucket.
        svc._check_compute_rate_limit(_request())
        with pytest.raises(HTTPException):
            svc._check_compute_rate_limit(_request({"Authorization": "Bearer alice-token"}))

    def test_session_key_does_not_hold_the_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(_sessions, "secret-session-token", _live_session("secret-session-token"))
        key = svc._client_key(_request({"X-Arango-Session": "secret-session-token"}))
        assert key.startswith("session:")
        assert "secret-session-token" not in key

    def test_non_bearer_authorization_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(_sessions, "tok", _live_session("tok"))
        assert svc._client_key(_request({"Authorization": "tok"})) == "ip:10.0.0.7"
        assert svc._client_key(_request({"Authorization": "Basic tok"})) == "ip:10.0.0.7"


class TestBucketMemory:
    def test_idle_keys_are_forgotten(self, fake_clock: dict[str, float]) -> None:
        bucket = svc._TokenBucket(capacity=5)
        for i in range(1_000):
            bucket.allow(f"k{i}")
        assert len(bucket._tokens) == 1_000

        fake_clock["t"] += 60.0
        bucket.allow("next")
        assert set(bucket._tokens) == {"next"}
        assert list(bucket._last_refill) == ["next"]

    def test_recent_keys_are_kept_with_their_count(self, fake_clock: dict[str, float]) -> None:
        bucket = svc._TokenBucket(capacity=2)
        assert bucket.allow("a") and bucket.allow("a")
        fake_clock["t"] += 30.0  # half a window: one token back
        bucket.allow("b")
        assert "a" in bucket._tokens
        assert bucket.allow("a") is True
        assert bucket.allow("a") is False

    def test_forgetting_changes_no_answer(self, fake_clock: dict[str, float]) -> None:
        # A key forgotten after a full idle window starts again at capacity,
        # exactly what refilling it would have given.
        bucket = svc._TokenBucket(capacity=3)
        assert [bucket.allow("a") for _ in range(4)] == [True, True, True, False]
        fake_clock["t"] += 60.0
        bucket.allow("other")
        assert "a" not in bucket._tokens
        assert [bucket.allow("a") for _ in range(4)] == [True, True, True, False]

    def test_concurrent_callers_never_overspend(self) -> None:
        bucket = svc._TokenBucket(capacity=50)
        results: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            for _ in range(20):
                allowed = bucket.allow("shared")
                with lock:
                    results.append(allowed)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 200 calls inside one test run: refill over that time is far below
        # one token per call, so the count allowed is capacity plus at most
        # a handful refilled — never the 200 a lost update could give.
        assert 50 <= sum(results) < 60


class _RefusingDb:
    def version(self):
        raise RuntimeError("connection refused (test stub)")


class _RefusingClient:
    """Stands in for ``arango.ArangoClient``: ``db().version()`` fails at once."""

    def __init__(self, hosts=None, **kwargs):
        self.hosts = hosts

    def db(self, name="_system", username="root", password="", **kwargs):
        return _RefusingDb()

    def close(self):
        pass


class TestLoginLimit:
    @pytest.fixture
    def client(self, monkeypatch: pytest.MonkeyPatch) -> TestClient:
        monkeypatch.setattr("arango_cypher.service.ArangoClient", _RefusingClient)
        monkeypatch.setattr(svc, "_login_bucket", svc._TokenBucket(capacity=2))
        return TestClient(svc.app)

    @staticmethod
    def _connect(client: TestClient, username: str = "root", url: str = "http://localhost:8529"):
        return client.post(
            "/connect",
            json={"url": url, "database": "_system", "username": username, "password": "guess"},
        )

    def test_repeated_attempts_on_one_account_get_429(self, client: TestClient) -> None:
        assert self._connect(client).status_code != 429
        assert self._connect(client).status_code != 429
        resp = self._connect(client)
        assert resp.status_code == 429
        assert "connect" in resp.json()["detail"]

    def test_other_accounts_from_the_same_address_are_not_blocked(self, client: TestClient) -> None:
        self._connect(client)
        self._connect(client)
        assert self._connect(client).status_code == 429
        assert self._connect(client, username="alice").status_code != 429
        assert self._connect(client, url="http://localhost:8530").status_code != 429

    def test_other_addresses_are_not_blocked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(svc, "_login_bucket", svc._TokenBucket(capacity=1))
        svc._check_login_rate_limit(_request(host="10.0.0.1"), "http://db:8529", "root")
        with pytest.raises(HTTPException):
            svc._check_login_rate_limit(_request(host="10.0.0.1"), "http://db:8529", "root")
        svc._check_login_rate_limit(_request(host="10.0.0.2"), "http://db:8529", "root")

    def test_login_key_does_not_hold_the_username(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bucket = svc._TokenBucket(capacity=5)
        monkeypatch.setattr(svc, "_login_bucket", bucket)
        svc._check_login_rate_limit(_request(), "http://db:8529", "some.person@example.com")
        (key,) = bucket._tokens
        assert "some.person" not in key
        assert key.startswith("login:ip:10.0.0.7:")

    def test_limit_comes_before_the_connection_attempt(self, client: TestClient, monkeypatch) -> None:
        attempts: list[str] = []

        class _CountingClient(_RefusingClient):
            def db(self, name="_system", username="root", password="", **kwargs):
                attempts.append(username)
                return super().db(name, username, password, **kwargs)

        monkeypatch.setattr("arango_cypher.service.ArangoClient", _CountingClient)
        for _ in range(5):
            self._connect(client)
        assert len(attempts) == 2


# Routes deliberately left without a rate limit. Each reads no database, or
# (``/connect/platform``) is reachable only through the platform gateway,
# whose single address would make an address-keyed limit throttle every user
# as one. ``POST /connect`` checks the login bucket inside the handler, keyed
# by the account it names. A new route must be limited or added here.
_UNLIMITED = {
    ("GET", "/health"),
    ("GET", "/connect/defaults"),
    ("GET", "/connect/platform"),
    ("POST", "/connect/platform"),
    ("GET", "/connect/platform/diagnostics"),
    ("POST", "/disconnect"),
    ("GET", "/cypher-profile"),
    ("GET", "/sample-queries"),
    ("GET", "/tools/schemas"),
    ("POST", "/connect"),
}
_LIMITERS = {"_check_compute_rate_limit", "_check_nl_rate_limit"}

# The Workbench's static files, served by ``arango_cypher.service.ui``. They
# read no database. The module registers them only when ``ui/dist`` exists,
# so a checkout with a built UI has them and CI, which builds none, does not;
# either way the check below must give the same answer.
_UI_MODULE = "arango_cypher.service.ui"
_UI_STATIC = {
    (method, path)
    for path in (
        "/",
        "/ui",
        "/ui/",
        "/ui/{full_path:path}",
        "/frontend",
        "/frontend/",
        "/frontend/{full_path:path}",
        "/assets/{asset_path:path}",
    )
    for method in ("GET", "HEAD")
} | {("GET", "/favicon.svg"), ("GET", "/icons.svg")}


def _api_routes() -> list[tuple[str, str, set[str], str]]:
    out = []
    for route in svc.app.routes:
        if not isinstance(route, APIRoute):
            continue
        deps = {getattr(d.call, "__name__", "") for d in route.dependant.dependencies}
        module = getattr(route.endpoint, "__module__", "")
        for method in route.methods:
            out.append((method, route.path, deps, module))
    return out


def _unlimited_routes() -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """The routes with no rate limit, split into (API, UI static files)."""
    api: set[tuple[str, str]] = set()
    ui: set[tuple[str, str]] = set()
    for method, path, deps, module in _api_routes():
        if deps & _LIMITERS:
            continue
        (ui if module == _UI_MODULE else api).add((method, path))
    return api, ui


def test_every_route_is_rate_limited_or_listed() -> None:
    api, ui = _unlimited_routes()
    assert api == _UNLIMITED
    # Present only with a built UI; when present, each one must be listed, so
    # a new route in the UI module has to choose too.
    assert ui <= _UI_STATIC, f"unlisted UI routes: {sorted(ui - _UI_STATIC)}"


def test_ui_static_routes_take_no_dependencies() -> None:
    # A UI route that needed a dependency (a session, a database) would be
    # doing more than serving a file, and would need a rate limit instead.
    for method, path, deps, module in _api_routes():
        if module == _UI_MODULE:
            assert not deps, f"{method} {path} has dependencies {sorted(deps)}"


def test_the_ui_split_does_not_hide_an_api_route() -> None:
    # Only routes defined in the UI module are set aside; an unlimited API
    # route is still caught, whether or not the UI is built.
    api_paths = {path for _, path, _, module in _api_routes() if module != _UI_MODULE}
    assert not api_paths & {path for _, path in _UI_STATIC}
