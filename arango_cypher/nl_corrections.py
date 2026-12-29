"""Local corrections store for the NL → Cypher pipeline.

Stores user-approved ``(question, cypher)`` pairs alongside an optional
mapping fingerprint and note. Each saved pair is fed back into the
:class:`FewShotIndex` so the BM25 retriever can surface it as a
few-shot example on future similar questions.

Each correction belongs to the user who saved it: its ``owner`` is the
server, user and database of that user's session
(:func:`arango_cypher.schema_acquire.schema_scope_key`), as in
:mod:`arango_cypher.corrections`. Listings, deletes and the examples fed to
the few-shot retriever see only the owner's own, so a pair one user saved
never steers another user's prompt. Rows from before owners were recorded
have none; they are dropped when the store opens.

This is the NL-layer counterpart to :mod:`arango_cypher.corrections`,
which sits at the Cypher → AQL layer. The two stores are intentionally
separate — they operate on different artifacts, have different lookup
keys, and have different invalidation triggers. Collocating them in a
single table would cross concerns without shared behavior.

Storage: SQLite file (default: ``nl_corrections.db`` next to
``corrections.db``). All data stays local — nothing is sent externally.

Cache-invalidation contract
---------------------------
Every mutating function (``save``, ``delete``, ``delete_all``) fires
:func:`_notify_cache_invalidation` at end of the write lock. The
nl2cypher core registers a listener via
:func:`register_invalidation_listener` so the process-wide
``FewShotIndex`` is rebuilt lazily on the next ``nl_to_cypher`` call.
Listeners that raise are logged and ignored so a misbehaving subscriber
never blocks a write.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from arango_query_core import mapping_hash as _canonical_mapping_hash

logger = logging.getLogger(__name__)

_DB_PATH = os.getenv("NL_CORRECTIONS_DB", "nl_corrections.db")
_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

_invalidation_listeners: list[Callable[[], None]] = []


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _conn.execute("PRAGMA journal_mode=WAL")
        _drop_ownerless_table(_conn)
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS nl_corrections (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                owner        TEXT    NOT NULL,
                question     TEXT    NOT NULL,
                cypher       TEXT    NOT NULL,
                mapping_hash TEXT    NOT NULL DEFAULT '',
                database     TEXT    NOT NULL DEFAULT '',
                created_at   TEXT    NOT NULL,
                note         TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        _conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_nl_corrections_owner
            ON nl_corrections (owner, id)
            """
        )
        _conn.commit()
    return _conn


def _drop_ownerless_table(conn: sqlite3.Connection) -> None:
    """Drop a table written before NL corrections had owners. Its rows say
    nothing about who saved them, so none may steer anyone's prompt."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(nl_corrections)")}
    if not columns or "owner" in columns:
        return
    (count,) = conn.execute("SELECT COUNT(*) FROM nl_corrections").fetchone()
    conn.execute("DROP INDEX IF EXISTS idx_nl_corrections_question")
    conn.execute("DROP TABLE nl_corrections")
    conn.commit()
    logger.warning(
        "NL corrections store %s: dropped %d correction(s) saved before NL corrections recorded their owner; "
        "each user saves their own again",
        _DB_PATH,
        count,
    )


def _require_owner(owner: str) -> str:
    if not isinstance(owner, str) or not owner:
        raise ValueError("an NL correction needs the owner's identity (server, user and database)")
    return owner


def _mapping_hash(mapping: dict[str, Any] | Any) -> str:
    """Module-private alias for :func:`arango_query_core.mapping_hash`.

    See the twin in :mod:`arango_cypher.corrections` for the reason the
    alias is retained: the canonical hash now lives in
    :mod:`arango_query_core.mapping` so the two correction stores share
    one source of truth. :mod:`tests.test_service_hardening` asserts on
    this module attribute directly — keeping the alias avoids
    re-pinning it in an adjacent PR.
    """
    return _canonical_mapping_hash(mapping)


@dataclass
class NLCorrection:
    id: int
    question: str
    cypher: str
    mapping_hash: str
    database: str
    created_at: str
    note: str


def register_invalidation_listener(listener: Callable[[], None]) -> None:
    """Register a callback fired after every mutating operation.

    The nl2cypher core uses this to invalidate its cached FewShotIndex
    so the next translation picks up the new corpus.
    """
    if listener not in _invalidation_listeners:
        _invalidation_listeners.append(listener)


def unregister_invalidation_listener(listener: Callable[[], None]) -> None:
    """Remove a previously-registered listener; no-op if not present."""
    if listener in _invalidation_listeners:
        _invalidation_listeners.remove(listener)


def _notify_cache_invalidation() -> None:
    for listener in list(_invalidation_listeners):
        try:
            listener()
        except Exception as exc:
            logger.info("nl_corrections invalidation listener failed: %s", exc)


def save(
    *,
    owner: str,
    question: str,
    cypher: str,
    mapping: dict[str, Any] | Any | None = None,
    database: str = "",
    note: str = "",
) -> int:
    """Save an ``(nl_question, approved_cypher)`` pair for *owner*. Returns
    the row id. Raises :class:`ValueError` when *owner* is empty.

    ``mapping`` is optional. When supplied, the fingerprint is stored so
    future work can narrow few-shot retrieval to mapping-compatible
    examples (not yet used — BM25 retrieves from the seed corpus plus the
    owner's corrections today).
    """
    _require_owner(owner)
    q = question.strip()
    c = cypher.strip()
    if not q or not c:
        raise ValueError("question and cypher must both be non-empty")
    mh = _mapping_hash(mapping) if mapping is not None else ""
    now = datetime.now(UTC).isoformat()
    with _lock:
        conn = _get_conn()
        cur = conn.execute(
            """INSERT INTO nl_corrections
               (owner, question, cypher, mapping_hash, database, created_at, note)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (owner, q, c, mh, database, now, note),
        )
        conn.commit()
        row_id = cur.lastrowid
    _notify_cache_invalidation()
    return row_id  # type: ignore[return-value]


def list_all(limit: int = 100, *, owner: str) -> list[NLCorrection]:
    """List *owner*'s corrections, most recent first; none for an empty owner."""
    if not owner:
        return []
    with _lock:
        conn = _get_conn()
        rows = conn.execute(
            """SELECT id, question, cypher, mapping_hash, database, created_at, note
               FROM nl_corrections
               WHERE owner = ?
               ORDER BY id DESC LIMIT ?""",
            (owner, limit),
        ).fetchall()
    return [
        NLCorrection(
            id=r[0],
            question=r[1],
            cypher=r[2],
            mapping_hash=r[3],
            database=r[4],
            created_at=r[5],
            note=r[6],
        )
        for r in rows
    ]


def all_examples(*, owner: str) -> list[tuple[str, str]]:
    """Return *owner*'s ``(question, cypher)`` pairs in insertion order;
    none for an empty owner.

    Called by the nl2cypher core when (re)building the default
    :class:`FewShotIndex`. The pairs are appended *after* the shipped
    corpora so, all else equal, a user's approved correction wins ties
    against a seed example with the same BM25 score.
    """
    if not owner:
        return []
    with _lock:
        conn = _get_conn()
        rows = conn.execute(
            """SELECT question, cypher
               FROM nl_corrections
               WHERE owner = ?
               ORDER BY id ASC""",
            (owner,),
        ).fetchall()
    return [(r[0], r[1]) for r in rows]


def delete(correction_id: int, *, owner: str) -> bool:
    """Delete *owner*'s correction by id. Returns True if it existed and was
    theirs; False for an empty owner."""
    if not owner:
        return False
    with _lock:
        conn = _get_conn()
        cur = conn.execute("DELETE FROM nl_corrections WHERE id = ? AND owner = ?", (correction_id, owner))
        conn.commit()
        existed = cur.rowcount > 0
    if existed:
        _notify_cache_invalidation()
    return existed


def delete_all(*, owner: str) -> int:
    """Delete all of *owner*'s corrections. Returns the count deleted; 0 for
    an empty owner."""
    if not owner:
        return 0
    with _lock:
        conn = _get_conn()
        cur = conn.execute("DELETE FROM nl_corrections WHERE owner = ?", (owner,))
        conn.commit()
        count = cur.rowcount
    if count > 0:
        _notify_cache_invalidation()
    return count
