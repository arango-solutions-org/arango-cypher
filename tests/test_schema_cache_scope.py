"""The in-memory schema cache is scoped to a server, a user and a database.

The service connects wherever ``/connect`` says and as whoever logs in. Keyed
by database name alone, a session was handed another server's schema for a
database of the same name, or a schema built by a user who can read
collections it cannot. The key (:func:`schema_acquire._cache_key`) now names
the server and the user too; a handle whose identity cannot be read does not
use the in-memory tier at all.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from arango import ArangoClient
from arango_query_core import MappingBundle

from arango_cypher import schema_acquire as sa
from arango_cypher.catalog import warm
from tests.helpers.db_identity import with_identity


def _token(**claims: Any) -> str:
    return jwt.encode(
        {"exp": int(time.time()) + 3600, **claims}, "test-signing-key-of-at-least-32-bytes", algorithm="HS256"
    )


def _bundle(entity: str) -> MappingBundle:
    return MappingBundle(
        conceptual_schema={"entities": [{"name": entity}]},
        physical_mapping={"entities": {entity: {"collectionName": entity.lower(), "style": "COLLECTION"}}},
        metadata={},
    )


@pytest.fixture(autouse=True)
def _empty_cache() -> Any:
    sa._mapping_cache.clear()
    yield
    sa._mapping_cache.clear()


# ── The identity python-arango's handles give ───────────────────────────


def test_a_basic_auth_handle_is_its_host_user_and_database() -> None:
    db = ArangoClient(hosts="http://h1:8529").db("IAM", username="alice", password="x")
    assert json.loads(sa._cache_key(db)) == ["http://h1:8529", "alice", "IAM"]


def test_a_platform_jwt_handle_is_the_token_user() -> None:
    db = ArangoClient(hosts="http://h1:8529").db(
        "IAM", auth_method="jwt", user_token=_token(preferred_username="bob")
    )
    assert json.loads(sa._cache_key(db)) == ["http://h1:8529", "bob", "IAM"]


def test_a_token_minted_for_the_user_shares_the_users_slot() -> None:
    """A background warm runs on a token the sidecar mints for the session's
    user (``superuser_token`` path); it must fill the session's slot."""
    client = ArangoClient(hosts="http://h1:8529")
    session_db = client.db("IAM", auth_method="jwt", user_token=_token(preferred_username="bob"))
    background_db = client.db("IAM", superuser_token=_token(preferred_username="bob"))
    assert sa._cache_key(background_db) == sa._cache_key(session_db)


def test_a_server_superuser_token_has_a_slot_of_its_own() -> None:
    client = ArangoClient(hosts="http://h1:8529")
    root_db = client.db("IAM", superuser_token=_token(iss="arangodb", server_id="s1"))
    user_db = client.db("IAM", auth_method="jwt", user_token=_token(preferred_username="bob"))
    assert sa._cache_key(root_db)
    assert sa._cache_key(root_db) != sa._cache_key(user_db)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (("http://h1:8529", "alice", "IAM"), ("http://h2:8529", "alice", "IAM")),
        (("http://h1:8529", "alice", "IAM"), ("http://h1:8529", "carol", "IAM")),
        (("http://h1:8529", "alice", "IAM"), ("http://h1:8529", "alice", "HR")),
    ],
    ids=["server", "user", "database"],
)
def test_handles_differing_in_one_part_have_different_keys(a: tuple, b: tuple) -> None:
    def handle(host: str, user: str, name: str) -> Any:
        return ArangoClient(hosts=host).db(name, username=user, password="x")

    assert sa._cache_key(handle(*a)) != sa._cache_key(handle(*b))
    assert sa._cache_key(handle(*a)) == sa._cache_key(handle(*a))


def test_a_handle_without_an_identity_has_no_key() -> None:
    db = SimpleNamespace(name="IAM")
    assert sa._cache_key(db) == ""
    db = SimpleNamespace(name="IAM", conn=SimpleNamespace(_hosts=["http://h1:8529"]), username=None)
    assert sa._cache_key(db) == ""


# ── What a session reads ───────────────────────────────────────────────


def _db(host: str, user: str, name: str = "IAM") -> Any:
    return with_identity(SimpleNamespace(name=name), host=host, user=user)


def _cache(db: Any, bundle: MappingBundle) -> None:
    sa._mapping_cache[sa._cache_key(db)] = (bundle, time.time(), "shape", "full")


@pytest.mark.parametrize(
    "other",
    [("http://h2:8529", "alice"), ("http://h1:8529", "carol")],
    ids=["same database name on another server", "another user on the same server"],
)
def test_a_session_is_not_served_another_sessions_mapping(other: tuple[str, str]) -> None:
    owner = _db("http://h1:8529", "alice")
    _cache(owner, _bundle("Secret"))

    assert sa.read_cached_mapping(_db(*other), cache_collection=None) is None
    assert sa.read_cached_mapping(owner, cache_collection=None).physical_mapping["entities"] == {
        "Secret": {"collectionName": "secret", "style": "COLLECTION"}
    }


def test_the_ttl_fast_path_is_per_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_mapping`` serves a fresh in-memory entry without looking at the
    database; another identity must not get it."""
    owner = _db("http://h1:8529", "alice")
    _cache(owner, _bundle("Secret"))
    built: list[Any] = []

    def build(db: Any, **_: Any) -> MappingBundle:
        built.append(db)
        return _bundle("Own")

    monkeypatch.setattr(sa, "_shape_fingerprint", lambda db, **_: "shape")
    monkeypatch.setattr(sa, "_full_fingerprint", lambda db, **_: "full")
    monkeypatch.setattr(sa, "_build_fresh_bundle", build)
    monkeypatch.setattr(sa, "_safe_refresh_statistics", lambda db, bundle: bundle)

    other = _db("http://h2:8529", "alice")
    assert set(sa.get_mapping(other, cache_collection=None).physical_mapping["entities"]) == {"Own"}
    assert built == [other]
    assert set(sa.get_mapping(owner, cache_collection=None).physical_mapping["entities"]) == {"Secret"}


def test_an_unknown_identity_never_shares_an_in_memory_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sa, "_shape_fingerprint", lambda db, **_: "shape")
    monkeypatch.setattr(sa, "_full_fingerprint", lambda db, **_: "full")
    monkeypatch.setattr(sa, "_build_fresh_bundle", lambda db, **_: _bundle("Own"))
    monkeypatch.setattr(sa, "_safe_refresh_statistics", lambda db, bundle: bundle)

    anonymous = SimpleNamespace(name="IAM")
    sa.get_mapping(anonymous, cache_collection=None)
    sa.get_mapping(anonymous, cache_collection=None, graph_name="G")
    assert sa._mapping_cache == {}


# ── Background warm bookkeeping ────────────────────────────────────────


def test_a_warm_on_one_server_does_not_mark_another_servers_database(monkeypatch: pytest.MonkeyPatch) -> None:
    on_h1 = _db("http://h1:8529", "alice")
    on_h2 = _db("http://h2:8529", "alice")
    assert warm.warm_scope(on_h1) != warm.warm_scope(on_h2)

    monkeypatch.setattr(warm, "_inflight", {warm._warm_key(warm.warm_scope(on_h1), None)})
    assert warm.is_warming(on_h1)
    assert not warm.is_warming(on_h2)


def test_a_warm_scope_without_an_identity_is_the_database_name() -> None:
    assert warm.warm_scope(SimpleNamespace(name="IAM")) == "IAM"
