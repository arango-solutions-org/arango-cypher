"""Local corrections store for Cypher→AQL transpiler learning.

Stores user-corrected AQL alongside the original Cypher query and mapping
fingerprint. When a matching correction exists for a given Cypher + mapping
pair, the corrected AQL is returned instead of the transpiled output.

Each correction belongs to the user who saved it: its ``owner`` is the
server, user and database of that user's session
(:func:`arango_cypher.schema_acquire.schema_scope_key`). Lookups, listings
and deletes see only the caller's own, so AQL one user saved never runs in
another user's request. Rows from before owners were recorded have none;
they are dropped when the store opens.

Storage: SQLite file (default: ``corrections.db`` in the working directory).
All data stays local — nothing is sent externally.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from arango_query_core import mapping_hash as _canonical_mapping_hash

logger = logging.getLogger(__name__)

_DB_PATH = os.getenv("CORRECTIONS_DB", "corrections.db")
_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _conn.execute("PRAGMA journal_mode=WAL")
        _drop_ownerless_table(_conn)
        _conn.execute("""
            CREATE TABLE IF NOT EXISTS aql_corrections (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                owner        TEXT    NOT NULL,
                cypher       TEXT    NOT NULL,
                mapping_hash TEXT    NOT NULL,
                database     TEXT    NOT NULL DEFAULT '',
                original_aql TEXT    NOT NULL,
                corrected_aql TEXT   NOT NULL,
                bind_vars    TEXT    NOT NULL DEFAULT '{}',
                created_at   TEXT    NOT NULL,
                note         TEXT    NOT NULL DEFAULT ''
            )
        """)
        _conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_corrections_owner_lookup
            ON aql_corrections (owner, cypher, mapping_hash)
        """)
        _conn.commit()
    return _conn


def _drop_ownerless_table(conn: sqlite3.Connection) -> None:
    """Drop a table written before corrections had owners. Its rows say
    nothing about who saved them, so none may be applied for anyone."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(aql_corrections)")}
    if not columns or "owner" in columns:
        return
    (count,) = conn.execute("SELECT COUNT(*) FROM aql_corrections").fetchone()
    conn.execute("DROP INDEX IF EXISTS idx_corrections_lookup")
    conn.execute("DROP TABLE aql_corrections")
    conn.commit()
    logger.warning(
        "corrections store %s: dropped %d correction(s) saved before corrections recorded their owner; "
        "each user saves their own again",
        _DB_PATH,
        count,
    )


def _require_owner(owner: str) -> str:
    if not isinstance(owner, str) or not owner:
        raise ValueError("a correction needs the owner's identity (server, user and database)")
    return owner


_COLUMNS = "id, cypher, mapping_hash, database, original_aql, corrected_aql, bind_vars, created_at, note"


def _row_to_correction(row: tuple[Any, ...]) -> Correction:
    return Correction(
        id=row[0],
        cypher=row[1],
        mapping_hash=row[2],
        database=row[3],
        original_aql=row[4],
        corrected_aql=row[5],
        bind_vars=json.loads(row[6]),
        created_at=row[7],
        note=row[8],
    )


def _mapping_hash(mapping: dict[str, Any] | Any) -> str:
    """Module-private alias for :func:`arango_query_core.mapping_hash`.

    Kept private (leading underscore) so external callers reach for the
    canonical ``arango_query_core.mapping_hash`` instead. The alias
    exists because :mod:`tests.test_service_hardening` asserts on this
    module attribute directly (pin for the ``corrections``/``nl_corrections``
    symmetry introduced in the 2026-04-26 hardening PR) and moving the
    assertion would be an unnecessary churn.
    """
    return _canonical_mapping_hash(mapping)


@dataclass
class Correction:
    id: int
    cypher: str
    mapping_hash: str
    database: str
    original_aql: str
    corrected_aql: str
    bind_vars: dict[str, Any]
    created_at: str
    note: str


def lookup(cypher: str, mapping: dict[str, Any] | Any, *, owner: str) -> Correction | None:
    """Find *owner*'s most recent correction for an exact Cypher + mapping
    match. An empty *owner* (an unidentified caller) has none."""
    if not owner:
        return None
    mh = _mapping_hash(mapping)
    normalized = cypher.strip()
    with _lock:
        conn = _get_conn()
        row = conn.execute(
            f"""SELECT {_COLUMNS}
               FROM aql_corrections
               WHERE owner = ? AND cypher = ? AND mapping_hash = ?
               ORDER BY id DESC LIMIT 1""",
            (owner, normalized, mh),
        ).fetchone()
    return None if row is None else _row_to_correction(row)


def save(
    *,
    owner: str,
    cypher: str,
    mapping: dict[str, Any] | Any,
    database: str = "",
    original_aql: str,
    corrected_aql: str,
    bind_vars: dict[str, Any] | None = None,
    note: str = "",
) -> int:
    """Save a correction for *owner*. Returns the row id.

    Raises :class:`ValueError` when *owner* is empty.
    """
    _require_owner(owner)
    mh = _mapping_hash(mapping)
    normalized = cypher.strip()
    now = datetime.now(UTC).isoformat()
    bv = json.dumps(bind_vars or {}, default=str)
    with _lock:
        conn = _get_conn()
        cur = conn.execute(
            """INSERT INTO aql_corrections
               (owner, cypher, mapping_hash, database, original_aql, corrected_aql,
                bind_vars, created_at, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (owner, normalized, mh, database, original_aql, corrected_aql, bv, now, note),
        )
        conn.commit()
        return cur.lastrowid  # type: ignore[return-value]


def list_all(limit: int = 100, *, owner: str) -> list[Correction]:
    """List *owner*'s corrections, most recent first."""
    if not owner:
        return []
    with _lock:
        conn = _get_conn()
        rows = conn.execute(
            f"""SELECT {_COLUMNS}
               FROM aql_corrections
               WHERE owner = ?
               ORDER BY id DESC LIMIT ?""",
            (owner, limit),
        ).fetchall()
    return [_row_to_correction(r) for r in rows]


def delete(correction_id: int, *, owner: str) -> bool:
    """Delete one of *owner*'s corrections by id. Returns True if it
    existed and was theirs."""
    if not owner:
        return False
    with _lock:
        conn = _get_conn()
        cur = conn.execute("DELETE FROM aql_corrections WHERE id = ? AND owner = ?", (correction_id, owner))
        conn.commit()
        return cur.rowcount > 0


def delete_all(*, owner: str) -> int:
    """Delete all of *owner*'s corrections. Returns count deleted."""
    if not owner:
        return 0
    with _lock:
        conn = _get_conn()
        cur = conn.execute("DELETE FROM aql_corrections WHERE owner = ?", (owner,))
        conn.commit()
        return cur.rowcount
