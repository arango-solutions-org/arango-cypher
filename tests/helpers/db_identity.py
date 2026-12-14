"""Give a fake database handle the server and user a python-arango one has.

The schema cache keys on the server (``db.conn._hosts``) and the user
(``db.username``) a handle connects to and as
(:func:`arango_cypher.schema_acquire._connection_identity`). A fake without
them has no identity, which turns the in-memory cache off for it. These are
the attribute names python-arango 8 uses; ``tests/test_schema_cache_scope.py``
checks them on real handles.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

DEFAULT_HOST = "http://localhost:8529"
DEFAULT_USER = "root"


def with_identity(db: Any, *, host: str = DEFAULT_HOST, user: str = DEFAULT_USER) -> Any:
    """Set *db*'s ``conn._hosts`` and ``username``; return *db*."""
    db.conn = SimpleNamespace(_hosts=[host])
    db.username = user
    return db
