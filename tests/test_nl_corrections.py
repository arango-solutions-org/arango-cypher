"""Tests for the NL-corrections store and its FewShotIndex integration.

Three concerns, three test groups:

1. :class:`TestStore` — CRUD round-trip against a temp SQLite file:
   save/list/delete/delete_all work and keep the insertion order that
   ``all_examples()`` depends on.

2. :class:`TestFewShotIntegration` — saving a correction invalidates the
   cached :class:`FewShotIndex` so the owner's next
   ``fewshot_index_for_owner()`` rebuild includes the new pair. The
   BM25 retriever then surfaces the pair for a semantically-similar
   question.

3. :class:`TestOwners` / :class:`TestPerOwnerFewShot` — each correction
   belongs to its owner: listings, deletes and the few-shot index of one
   owner never hold another's, and a store from before owners is dropped.

The HTTP routes and ``/nl2cypher`` are covered, with two users' sessions, by
``tests/test_nl_corrections_per_user.py``.

Every test runs with an isolated SQLite file (via monkeypatching
``_DB_PATH`` + nulling the cached connection) so the suite stays
hermetic and leaves no ``nl_corrections.db`` on the developer machine.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import OrderedDict

import pytest

from arango_cypher import nl_corrections
from arango_cypher.nl2cypher import _core as nl2cypher_core

ALICE = '["http://localhost:8529", "alice", "shop"]'
BOB = '["http://localhost:8529", "bob", "shop"]'


@pytest.fixture
def fresh_store(tmp_path, monkeypatch):
    """Point the store at a fresh temp SQLite file for every test.

    Also clears registered invalidation listeners so each test controls
    its own listener set, and resets the FewShotIndex cache so no test
    inherits state from a previous one.
    """
    db_path = tmp_path / "nl_corrections.db"
    monkeypatch.setattr(nl_corrections, "_DB_PATH", str(db_path))
    monkeypatch.setattr(nl_corrections, "_conn", None)
    monkeypatch.setattr(nl_corrections, "_invalidation_listeners", [])
    # Also reset the nl2cypher core cache + listener-registration flag.
    monkeypatch.setattr(nl2cypher_core, "_DEFAULT_FEWSHOT_INDEX", None)
    monkeypatch.setattr(nl2cypher_core, "_DEFAULT_FEWSHOT_RESOLVED", False)
    monkeypatch.setattr(nl2cypher_core, "_DEFAULT_FEWSHOT_INVALIDATION_REGISTERED", False)
    monkeypatch.setattr(nl2cypher_core, "_OWNER_FEWSHOT_INDEXES", OrderedDict())
    yield db_path
    # Close the sqlite connection so the temp file can be cleaned up on Windows.
    if nl_corrections._conn is not None:
        nl_corrections._conn.close()
        nl_corrections._conn = None


# ---------------------------------------------------------------------------
# TestStore
# ---------------------------------------------------------------------------


class TestStore:
    def test_save_and_list(self, fresh_store):
        row_id = nl_corrections.save(
            owner=ALICE,
            question="How many movies are there?",
            cypher="MATCH (m:Movie) RETURN count(m)",
        )
        assert isinstance(row_id, int) and row_id > 0

        items = nl_corrections.list_all(owner=ALICE)
        assert len(items) == 1
        assert items[0].question == "How many movies are there?"
        assert items[0].cypher == "MATCH (m:Movie) RETURN count(m)"
        assert items[0].mapping_hash == ""
        assert items[0].created_at

    def test_save_rejects_blank_question_or_cypher(self, fresh_store):
        with pytest.raises(ValueError):
            nl_corrections.save(owner=ALICE, question="  ", cypher="MATCH (n) RETURN n")
        with pytest.raises(ValueError):
            nl_corrections.save(owner=ALICE, question="what?", cypher="   ")

    def test_save_with_mapping_records_fingerprint(self, fresh_store):
        mapping = {
            "conceptual_schema": {"entities": [{"label": "Movie"}]},
            "physical_mapping": {"entities": {"Movie": {"collectionName": "movies"}}},
        }
        nl_corrections.save(
            owner=ALICE,
            question="List all movies",
            cypher="MATCH (m:Movie) RETURN m",
            mapping=mapping,
        )
        items = nl_corrections.list_all(owner=ALICE)
        assert len(items) == 1
        assert items[0].mapping_hash  # non-empty, 16 hex chars
        assert len(items[0].mapping_hash) == 16

    def test_all_examples_preserves_insertion_order(self, fresh_store):
        nl_corrections.save(owner=ALICE, question="Q1", cypher="MATCH () RETURN 1")
        nl_corrections.save(owner=ALICE, question="Q2", cypher="MATCH () RETURN 2")
        nl_corrections.save(owner=ALICE, question="Q3", cypher="MATCH () RETURN 3")

        pairs = nl_corrections.all_examples(owner=ALICE)
        assert pairs == [
            ("Q1", "MATCH () RETURN 1"),
            ("Q2", "MATCH () RETURN 2"),
            ("Q3", "MATCH () RETURN 3"),
        ]

    def test_delete_removes_single_row(self, fresh_store):
        id1 = nl_corrections.save(owner=ALICE, question="Q1", cypher="C1")
        id2 = nl_corrections.save(owner=ALICE, question="Q2", cypher="C2")

        assert nl_corrections.delete(id1, owner=ALICE) is True
        remaining = {c.id for c in nl_corrections.list_all(owner=ALICE)}
        assert remaining == {id2}

    def test_delete_returns_false_for_missing_id(self, fresh_store):
        assert nl_corrections.delete(9999, owner=ALICE) is False

    def test_delete_all_returns_count(self, fresh_store):
        nl_corrections.save(owner=ALICE, question="Q1", cypher="C1")
        nl_corrections.save(owner=ALICE, question="Q2", cypher="C2")
        assert nl_corrections.delete_all(owner=ALICE) == 2
        assert nl_corrections.list_all(owner=ALICE) == []

    def test_delete_all_on_empty_is_zero(self, fresh_store):
        assert nl_corrections.delete_all(owner=ALICE) == 0


# ---------------------------------------------------------------------------
# TestListeners
# ---------------------------------------------------------------------------


class TestListeners:
    def test_save_fires_listener(self, fresh_store):
        calls: list[int] = []
        nl_corrections.register_invalidation_listener(lambda: calls.append(1))
        nl_corrections.save(owner=ALICE, question="Q", cypher="MATCH () RETURN 1")
        assert calls == [1]

    def test_delete_fires_listener_only_on_hit(self, fresh_store):
        calls: list[int] = []
        nl_corrections.register_invalidation_listener(lambda: calls.append(1))

        row_id = nl_corrections.save(owner=ALICE, question="Q", cypher="MATCH () RETURN 1")
        assert calls == [1]

        assert nl_corrections.delete(9999, owner=ALICE) is False
        assert calls == [1]

        assert nl_corrections.delete(row_id, owner=ALICE) is True
        assert calls == [1, 1]

    def test_delete_all_fires_listener_only_when_nonempty(self, fresh_store):
        calls: list[int] = []
        nl_corrections.register_invalidation_listener(lambda: calls.append(1))

        assert nl_corrections.delete_all(owner=ALICE) == 0
        assert calls == []

        nl_corrections.save(owner=ALICE, question="Q", cypher="MATCH () RETURN 1")
        nl_corrections.delete_all(owner=ALICE)
        assert calls == [1, 1]  # one for save, one for delete_all

    def test_failing_listener_does_not_break_writes(self, fresh_store):
        def _bad() -> None:
            raise RuntimeError("boom")

        nl_corrections.register_invalidation_listener(_bad)
        row_id = nl_corrections.save(owner=ALICE, question="Q", cypher="MATCH () RETURN 1")
        assert row_id > 0

    def test_unregister_removes_listener(self, fresh_store):
        calls: list[int] = []

        def _l() -> None:
            calls.append(1)

        nl_corrections.register_invalidation_listener(_l)
        nl_corrections.unregister_invalidation_listener(_l)
        nl_corrections.save(owner=ALICE, question="Q", cypher="MATCH () RETURN 1")
        assert calls == []


# ---------------------------------------------------------------------------
# TestFewShotIntegration
# ---------------------------------------------------------------------------


class TestFewShotIntegration:
    def test_correction_appears_in_fewshot_index_after_save(self, fresh_store):
        # Cold-start: build the index, note its size.
        index_before = nl2cypher_core.fewshot_index_for_owner(ALICE)
        pytest.importorskip("rank_bm25")  # integration requires BM25
        assert index_before is not None
        size_before = len(index_before.examples)

        nl_corrections.save(
            owner=ALICE,
            question="How many actors have won an Oscar?",
            cypher="MATCH (p:Person)-[:WON]->(a:Award) RETURN count(DISTINCT p)",
        )

        index_after = nl2cypher_core.fewshot_index_for_owner(ALICE)
        assert index_after is not None
        assert len(index_after.examples) == size_before + 1

        # The new pair must be present, in insertion-order (appended last).
        last_question, last_cypher = index_after.examples[-1]
        assert last_question == "How many actors have won an Oscar?"
        assert "MATCH (p:Person)-[:WON]->(a:Award)" in last_cypher

    def test_bm25_retrieves_the_correction_for_similar_question(self, fresh_store):
        pytest.importorskip("rank_bm25")

        nl_corrections.save(
            owner=ALICE,
            question="How many actors have won an Oscar?",
            cypher="MATCH (p:Person)-[:WON]->(a:Award) RETURN count(DISTINCT p)",
        )

        index = nl2cypher_core.fewshot_index_for_owner(ALICE)
        assert index is not None
        hits = index.retrieve("count of actors with Oscar awards", k=3)
        matched_questions = [q for q, _ in hits]
        assert any("won an Oscar" in q for q in matched_questions), (
            f"BM25 should surface the saved correction; got {matched_questions}"
        )

    def test_delete_triggers_rebuild_so_example_disappears(self, fresh_store):
        pytest.importorskip("rank_bm25")

        row_id = nl_corrections.save(
            owner=ALICE,
            question="List very obscure wombat wrangling queries",
            cypher="MATCH (w:Wombat) RETURN w",
        )
        index1 = nl2cypher_core.fewshot_index_for_owner(ALICE)
        assert index1 is not None
        assert any("wombat" in q.lower() for q, _ in index1.examples)

        nl_corrections.delete(row_id, owner=ALICE)

        index2 = nl2cypher_core.fewshot_index_for_owner(ALICE)
        assert index2 is not None
        assert not any("wombat" in q.lower() for q, _ in index2.examples)


# ---------------------------------------------------------------------------
# TestOwners
# ---------------------------------------------------------------------------


class TestOwners:
    def test_save_needs_an_owner(self, fresh_store):
        for owner in ("", None):
            with pytest.raises(ValueError, match="owner"):
                nl_corrections.save(owner=owner, question="Q", cypher="MATCH () RETURN 1")  # type: ignore[arg-type]

    def test_list_and_examples_hold_only_the_owners_own(self, fresh_store):
        nl_corrections.save(owner=ALICE, question="alice asks", cypher="MATCH (a) RETURN a")
        nl_corrections.save(owner=BOB, question="bob asks", cypher="MATCH (b) RETURN b")

        assert [c.question for c in nl_corrections.list_all(owner=ALICE)] == ["alice asks"]
        assert nl_corrections.all_examples(owner=BOB) == [("bob asks", "MATCH (b) RETURN b")]

    def test_an_empty_owner_sees_nothing(self, fresh_store):
        nl_corrections.save(owner=ALICE, question="Q", cypher="MATCH () RETURN 1")

        assert nl_corrections.list_all(owner="") == []
        assert nl_corrections.all_examples(owner="") == []
        assert nl_corrections.delete_all(owner="") == 0
        assert len(nl_corrections.list_all(owner=ALICE)) == 1

    def test_another_owners_correction_cannot_be_deleted(self, fresh_store):
        row_id = nl_corrections.save(owner=ALICE, question="Q", cypher="MATCH () RETURN 1")

        assert nl_corrections.delete(row_id, owner=BOB) is False
        assert nl_corrections.delete(row_id, owner="") is False
        assert nl_corrections.delete_all(owner=BOB) == 0
        assert [c.id for c in nl_corrections.list_all(owner=ALICE)] == [row_id]

    def test_a_store_from_before_owners_is_dropped(self, fresh_store, caplog):
        legacy = sqlite3.connect(fresh_store)
        legacy.execute(
            """CREATE TABLE nl_corrections (
                   id INTEGER PRIMARY KEY AUTOINCREMENT, question TEXT NOT NULL,
                   cypher TEXT NOT NULL, mapping_hash TEXT NOT NULL DEFAULT '',
                   database TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
                   note TEXT NOT NULL DEFAULT '')"""
        )
        legacy.execute("CREATE INDEX idx_nl_corrections_question ON nl_corrections (question)")
        legacy.execute(
            "INSERT INTO nl_corrections (question, cypher, created_at) VALUES ('old', 'MATCH (o) RETURN o', 'then')"
        )
        legacy.commit()
        legacy.close()

        with caplog.at_level(logging.WARNING, logger="arango_cypher.nl_corrections"):
            assert nl_corrections.all_examples(owner=ALICE) == []
        assert "dropped 1 correction(s)" in caplog.text

        nl_corrections.save(owner=ALICE, question="new", cypher="MATCH (n) RETURN n")
        assert [c.question for c in nl_corrections.list_all(owner=ALICE)] == ["new"]


# ---------------------------------------------------------------------------
# TestPerOwnerFewShot
# ---------------------------------------------------------------------------


class TestPerOwnerFewShot:
    def test_one_owners_correction_is_not_in_anothers_index(self, fresh_store):
        pytest.importorskip("rank_bm25")
        nl_corrections.save(
            owner=ALICE, question="List the wombat wranglers", cypher="MATCH (w:Wombat) RETURN w"
        )

        def wombats(index):
            return [q for q, _ in (index.examples if index is not None else []) if "wombat" in q.lower()]

        assert wombats(nl2cypher_core.fewshot_index_for_owner(ALICE)) == ["List the wombat wranglers"]
        assert wombats(nl2cypher_core.fewshot_index_for_owner(BOB)) == []
        assert wombats(nl2cypher_core.fewshot_index_for_owner("")) == []
        assert wombats(nl2cypher_core._get_default_fewshot_index()) == []

    def test_an_owner_without_corrections_gets_the_seed_index(self, fresh_store):
        seed = nl2cypher_core._get_default_fewshot_index()
        assert nl2cypher_core.fewshot_index_for_owner(BOB) is seed
        assert nl2cypher_core.fewshot_index_for_owner("") is seed

    def test_the_owners_index_is_cached_until_a_write(self, fresh_store):
        pytest.importorskip("rank_bm25")
        nl_corrections.save(owner=ALICE, question="Q1", cypher="MATCH () RETURN 1")
        first = nl2cypher_core.fewshot_index_for_owner(ALICE)
        assert nl2cypher_core.fewshot_index_for_owner(ALICE) is first

        nl_corrections.save(owner=ALICE, question="Q2", cypher="MATCH () RETURN 2")
        second = nl2cypher_core.fewshot_index_for_owner(ALICE)
        assert second is not first
        assert second is not None and second.examples[-2:] == [
            ("Q1", "MATCH () RETURN 1"),
            ("Q2", "MATCH () RETURN 2"),
        ]

    def test_the_cache_holds_at_most_its_size_of_owners(self, fresh_store, monkeypatch):
        pytest.importorskip("rank_bm25")
        monkeypatch.setattr(nl2cypher_core, "OWNER_FEWSHOT_CACHE_SIZE", 2)
        owners = [f'["h", "user{i}", "db"]' for i in range(3)]
        for owner in owners:
            nl_corrections.save(owner=owner, question=f"Q {owner}", cypher="MATCH () RETURN 1")
        for owner in owners:
            nl2cypher_core.fewshot_index_for_owner(owner)

        assert list(nl2cypher_core._OWNER_FEWSHOT_INDEXES) == owners[1:]

    def test_an_index_read_before_a_write_is_not_cached_after_it(self, fresh_store, monkeypatch):
        pytest.importorskip("rank_bm25")
        nl_corrections.save(owner=ALICE, question="before", cypher="MATCH () RETURN 1")
        real_all_examples = nl_corrections.all_examples

        def read_then_write(*, owner: str) -> list[tuple[str, str]]:
            pairs = real_all_examples(owner=owner)
            nl_corrections.save(owner=owner, question="during", cypher="MATCH () RETURN 2")
            return pairs

        monkeypatch.setattr(nl_corrections, "all_examples", read_then_write)
        nl2cypher_core.fewshot_index_for_owner(ALICE)
        monkeypatch.setattr(nl_corrections, "all_examples", real_all_examples)

        assert ALICE not in nl2cypher_core._OWNER_FEWSHOT_INDEXES
        index = nl2cypher_core.fewshot_index_for_owner(ALICE)
        assert index is not None and index.examples[-1] == ("during", "MATCH () RETURN 2")

    def test_an_unreadable_store_gives_the_seed_index_uncached(self, fresh_store, monkeypatch, caplog):
        def broken(*, owner: str) -> list[tuple[str, str]]:
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(nl_corrections, "all_examples", broken)
        with caplog.at_level(logging.WARNING, logger="arango_cypher.nl2cypher._core"):
            index = nl2cypher_core.fewshot_index_for_owner(ALICE)

        assert index is nl2cypher_core._get_default_fewshot_index()
        assert ALICE not in nl2cypher_core._OWNER_FEWSHOT_INDEXES
        assert "disk I/O error" in caplog.text
