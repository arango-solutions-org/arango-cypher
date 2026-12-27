"""The Cypher→AQL corrections store keeps each user's corrections to them.

``arango_cypher.corrections`` records the owner of every correction (the
server, user and database of the session that saved it) and reads, lists and
deletes only the caller's own. A store written before owners were recorded is
dropped when it opens: its rows say nothing about who saved them. The HTTP
side is ``tests/test_corrections_per_user.py``.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from arango_cypher import corrections

_ALICE = '["http://localhost:8529", "alice", "shop"]'
_BOB = '["http://localhost:8529", "bob", "shop"]'
_MAPPING: dict[str, Any] = {"conceptualSchema": {"entities": []}, "physicalMapping": {"entities": {}}}
_CYPHER = "MATCH (n:User) RETURN n"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    db_path = tmp_path / "corrections.db"
    monkeypatch.setattr(corrections, "_DB_PATH", str(db_path))
    monkeypatch.setattr(corrections, "_conn", None)
    yield db_path
    if corrections._conn is not None:
        corrections._conn.close()
        corrections._conn = None


def _save(owner: str, corrected_aql: str = "FOR u IN users RETURN u", cypher: str = _CYPHER) -> int:
    return corrections.save(
        owner=owner,
        cypher=cypher,
        mapping=_MAPPING,
        database="shop",
        original_aql="FOR u IN @@collection RETURN u",
        corrected_aql=corrected_aql,
    )


class TestOwnerScope:
    def test_lookup_finds_only_the_owners_correction(self, store: Path) -> None:
        _save(_ALICE, "RETURN 'alice'")
        found = corrections.lookup(_CYPHER, _MAPPING, owner=_ALICE)
        assert found is not None and found.corrected_aql == "RETURN 'alice'"
        assert corrections.lookup(_CYPHER, _MAPPING, owner=_BOB) is None

    def test_each_owner_gets_their_own_latest(self, store: Path) -> None:
        _save(_ALICE, "RETURN 'alice-1'")
        _save(_BOB, "RETURN 'bob'")
        _save(_ALICE, "RETURN 'alice-2'")
        alice = corrections.lookup(_CYPHER, _MAPPING, owner=_ALICE)
        bob = corrections.lookup(_CYPHER, _MAPPING, owner=_BOB)
        assert (alice and alice.corrected_aql, bob and bob.corrected_aql) == (
            "RETURN 'alice-2'",
            "RETURN 'bob'",
        )

    def test_listing_is_scoped(self, store: Path) -> None:
        _save(_ALICE, "RETURN 'alice'")
        _save(_BOB, "RETURN 'bob'")
        assert [c.corrected_aql for c in corrections.list_all(owner=_ALICE)] == ["RETURN 'alice'"]

    def test_another_owners_correction_cannot_be_deleted(self, store: Path) -> None:
        row_id = _save(_ALICE)
        assert corrections.delete(row_id, owner=_BOB) is False
        assert corrections.lookup(_CYPHER, _MAPPING, owner=_ALICE) is not None
        assert corrections.delete(row_id, owner=_ALICE) is True
        assert corrections.lookup(_CYPHER, _MAPPING, owner=_ALICE) is None

    def test_delete_all_removes_only_the_owners(self, store: Path) -> None:
        _save(_ALICE)
        _save(_ALICE, cypher="MATCH (m:Movie) RETURN m")
        _save(_BOB)
        assert corrections.delete_all(owner=_ALICE) == 2
        assert corrections.lookup(_CYPHER, _MAPPING, owner=_BOB) is not None

    def test_an_unidentified_caller_has_no_corrections(self, store: Path) -> None:
        _save(_ALICE)
        assert corrections.lookup(_CYPHER, _MAPPING, owner="") is None
        assert corrections.list_all(owner="") == []
        assert corrections.delete_all(owner="") == 0

    def test_saving_needs_an_owner(self, store: Path) -> None:
        with pytest.raises(ValueError, match="owner"):
            _save("")


class TestStoreWithoutOwners:
    def _write_old_store(self, path: Path) -> None:
        conn = sqlite3.connect(path)
        conn.execute(
            """CREATE TABLE aql_corrections (
                id INTEGER PRIMARY KEY AUTOINCREMENT, cypher TEXT NOT NULL,
                mapping_hash TEXT NOT NULL, database TEXT NOT NULL DEFAULT '',
                original_aql TEXT NOT NULL, corrected_aql TEXT NOT NULL,
                bind_vars TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '')"""
        )
        conn.execute("CREATE INDEX idx_corrections_lookup ON aql_corrections (cypher, mapping_hash)")
        conn.execute(
            "INSERT INTO aql_corrections (cypher, mapping_hash, original_aql, corrected_aql, created_at) "
            "VALUES (?, ?, 'x', 'RETURN 1', 'then')",
            (_CYPHER, corrections._mapping_hash(_MAPPING)),
        )
        conn.commit()
        conn.close()

    def test_it_is_dropped_when_the_store_opens(self, store: Path, caplog: pytest.LogCaptureFixture) -> None:
        self._write_old_store(store)
        with caplog.at_level(logging.WARNING, logger="arango_cypher.corrections"):
            assert corrections.lookup(_CYPHER, _MAPPING, owner=_ALICE) is None
        assert "dropped 1 correction(s)" in caplog.text
        columns = {row[1] for row in corrections._get_conn().execute("PRAGMA table_info(aql_corrections)")}
        assert "owner" in columns
        _save(_ALICE)
        assert corrections.lookup(_CYPHER, _MAPPING, owner=_ALICE) is not None

    def test_a_current_store_is_kept(self, store: Path, caplog: pytest.LogCaptureFixture) -> None:
        _save(_ALICE)
        corrections._conn.close()  # type: ignore[union-attr]
        corrections._conn = None
        with caplog.at_level(logging.WARNING, logger="arango_cypher.corrections"):
            assert corrections.lookup(_CYPHER, _MAPPING, owner=_ALICE) is not None
        assert "dropped" not in caplog.text
