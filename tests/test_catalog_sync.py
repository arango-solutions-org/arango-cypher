"""Tests for arango_cypher.catalog.sync — the out-of-band catalog refresher."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from arango_query_core import MappingBundle, MappingSource

import arango_cypher.catalog.sync as sync_mod
from arango_cypher.catalog.registry import CatalogRegistry, DatabaseEntry
from arango_cypher.catalog.sync import sync_entry, sync_once


def _bundle(n_entities: int = 2, n_rels: int = 1) -> MappingBundle:
    return MappingBundle(
        conceptual_schema={
            "entities": [{"name": f"E{i}"} for i in range(n_entities)],
            "relationships": [{"type": f"R{i}"} for i in range(n_rels)],
        },
        physical_mapping={"entities": {}, "relationships": {}},
        metadata={},
        source=MappingSource(kind="schema_analyzer_export"),
    )


def _entry(graphs=()) -> DatabaseEntry:
    return DatabaseEntry(
        name="kg",
        url="https://host/",
        database="KG",
        username="root",
        password="pw",
        graphs=tuple(graphs),
    )


class TestSyncEntry:
    def test_sync_whole_db_and_each_graph(self, monkeypatch):
        calls: list[str | None] = []

        def fake_get_mapping(db, *, force_refresh, graph_name=None, **kw):
            assert force_refresh is True
            calls.append(graph_name)
            return _bundle()

        monkeypatch.setattr(sync_mod, "_connect", lambda entry: object())
        monkeypatch.setattr("arango_cypher.schema_acquire.get_mapping", fake_get_mapping)

        results = sync_entry(_entry(graphs=["G1", "G2"]))

        # Unscoped + each named graph.
        assert calls == [None, "G1", "G2"]
        assert all(r.ok for r in results)
        assert [r.graph for r in results] == [None, "G1", "G2"]
        assert results[0].entities == 2
        assert results[0].relationships == 1
        assert results[0].source == "schema_analyzer_export"

    def test_connect_failure_yields_single_failed_result(self, monkeypatch):
        def boom(entry):
            raise RuntimeError("no route to host")

        monkeypatch.setattr(sync_mod, "_connect", boom)
        results = sync_entry(_entry())
        assert len(results) == 1
        assert results[0].ok is False
        assert "connect failed" in results[0].error

    def test_one_target_failure_does_not_abort_others(self, monkeypatch):
        def fake_get_mapping(db, *, force_refresh, graph_name=None, **kw):
            if graph_name == "G1":
                raise ValueError("analyzer exploded")
            return _bundle()

        monkeypatch.setattr(sync_mod, "_connect", lambda entry: object())
        monkeypatch.setattr("arango_cypher.schema_acquire.get_mapping", fake_get_mapping)

        results = sync_entry(_entry(graphs=["G1", "G2"]))
        by_graph = {r.graph: r for r in results}
        assert by_graph[None].ok is True
        assert by_graph["G1"].ok is False
        assert "analyzer exploded" in by_graph["G1"].error
        assert by_graph["G2"].ok is True


class TestSyncOnce:
    def test_iterates_all_databases(self, monkeypatch):
        seen: list[str] = []

        def fake_get_mapping(db, *, force_refresh, graph_name=None, **kw):
            seen.append(getattr(db, "_name", "?"))
            return _bundle()

        class _DB:
            def __init__(self, name):
                self._name = name

        registry = CatalogRegistry(
            databases=(
                DatabaseEntry(name="a", url="u", database="A", username="r", password="p"),
                DatabaseEntry(name="b", url="u", database="B", username="r", password="p"),
            ),
            interval_seconds=10,
            source="test",
        )
        monkeypatch.setattr(sync_mod, "_connect", lambda entry: _DB(entry.database))
        monkeypatch.setattr("arango_cypher.schema_acquire.get_mapping", fake_get_mapping)

        results = sync_once(registry)
        assert len(results) == 2
        assert all(r.ok for r in results)
        assert set(seen) == {"A", "B"}

    def test_empty_registry_returns_empty(self):
        registry = CatalogRegistry(databases=(), source="empty")
        assert sync_once(registry) == []


class _RecordingClient:
    """Stands in for ``arango.ArangoClient``; the signatures mirror the real
    ``__init__`` (``hosts`` first, ``verify_override`` among the options) and
    ``db`` (``verify`` asks for a request to the server on opening)."""

    instances: list[_RecordingClient] = []

    def __init__(
        self,
        hosts: str | list[str] = "http://127.0.0.1:8529",
        verify_override: bool | str | None = None,
        **_kwargs: Any,
    ):
        self.hosts = hosts
        self.verify_override = verify_override
        self.opened: list[dict[str, Any]] = []
        _RecordingClient.instances.append(self)

    def db(
        self,
        name: str = "_system",
        username: str = "root",
        password: str = "",
        verify: bool = False,
        auth_method: str = "basic",
        user_token: str | None = None,
        superuser_token: str | None = None,
    ) -> object:
        self.opened.append({"name": name, "username": username, "verify": verify, "auth_method": auth_method})
        return object()


@pytest.fixture
def recording_client(monkeypatch: pytest.MonkeyPatch) -> type[_RecordingClient]:
    _RecordingClient.instances = []
    monkeypatch.setattr("arango.ArangoClient", _RecordingClient)
    return _RecordingClient


def _entry_with(
    verify_ssl: bool = True, *, url: str = "https://host/", auth_method: str | None = None
) -> DatabaseEntry:
    return DatabaseEntry(
        name="kg",
        url=url,
        database="KG",
        username="root",
        password="pw",
        verify_ssl=verify_ssl,
        auth_method=auth_method,
    )


class TestConnectTls:
    @pytest.mark.parametrize("verify_ssl", [True, False])
    def test_verify_ssl_is_the_tls_check(self, recording_client, verify_ssl: bool) -> None:
        # Before: verify_ssl went to db(verify=...), which only decides whether
        # to call the server on opening, so verify_ssl=false never turned the
        # certificate check off.
        sync_mod._connect(_entry_with(verify_ssl))
        (client,) = recording_client.instances
        assert client.hosts == "https://host/"
        assert client.verify_override is verify_ssl

    @pytest.mark.parametrize("verify_ssl", [True, False])
    def test_server_is_always_checked_on_opening(self, recording_client, verify_ssl: bool) -> None:
        sync_mod._connect(_entry_with(verify_ssl))
        (client,) = recording_client.instances
        assert client.opened == [{"name": "KG", "username": "root", "verify": True, "auth_method": "jwt"}]

    def test_unverified_tls_is_logged(self, recording_client, caplog) -> None:
        with caplog.at_level(logging.WARNING, logger=sync_mod.logger.name):
            sync_mod._connect(_entry_with(False))
        assert any("not verified" in r.getMessage() and "kg" in r.getMessage() for r in caplog.records)

    def test_verified_tls_logs_nothing(self, recording_client, caplog) -> None:
        with caplog.at_level(logging.WARNING, logger=sync_mod.logger.name):
            sync_mod._connect(_entry_with(True))
        assert not caplog.records


class TestConnectAuth:
    @pytest.mark.parametrize(
        ("url", "auth_method", "expected"),
        [
            # Before: always basic, which platform clusters refuse over HTTPS.
            ("https://host/", None, "jwt"),
            ("http://localhost:8529", None, "basic"),
            ("https://host/", "basic", "basic"),
            ("http://localhost:8529", "jwt", "jwt"),
        ],
    )
    def test_sign_in_method(self, recording_client, url, auth_method, expected) -> None:
        sync_mod._connect(_entry_with(url=url, auth_method=auth_method))
        (client,) = recording_client.instances
        assert client.opened[0]["auth_method"] == expected
