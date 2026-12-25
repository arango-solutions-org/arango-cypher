"""Layer 4's scan and index rewrites on ArangoDB, checked by Layer 5.

A real EXPLAIN fuses the injected ``FILTER`` into the scan or the index
lookup and resolves ``@tenantId`` to its value, so Layer 4 has to read the
plan the way Layer 5 does to see its own predicate on a second pass. The
unit counterparts are ``TestAlreadyScopedAsLayer5ReadsIt`` in
``tests/test_tenant_ast_aql.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.tenant_ast_aql import inject_tenant_scope
from arango_cypher.tenant_plan_validator import validate_plan
from tests.test_tenant_plan_validator import _FakeSession, _manifest, _sharding_profile

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_rewrite_it"
_A = "tenant-A-uuid"
_ASSETS = {"a1": _A, "a2": _A, "b1": "tenant-B-uuid", "b2": "tenant-B-uuid"}


@pytest.fixture(scope="module", params=["scan", "index"])
def db(request: pytest.FixtureRequest) -> Iterator[Any]:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("RUN_INTEGRATION=1 required")
    user = os.environ.get("ARANGO_USER", "root")
    password = os.environ.get("ARANGO_PASS", "openSesame")
    client = ArangoClient(hosts=os.environ.get("ARANGO_URL", "http://localhost:8529"))
    sys_db = client.db("_system", username=user, password=password)
    if sys_db.has_database(_DB):
        sys_db.delete_database(_DB)
    sys_db.create_database(_DB)
    try:
        database = client.db(_DB, username=user, password=password)
        assets = database.create_collection("Asset")
        assets.import_bulk([{"_key": k, "TENANT_HEX_ID": t, "name": k} for k, t in _ASSETS.items()])
        if request.param == "index":
            assets.add_index({"type": "persistent", "fields": ["TENANT_HEX_ID"]})
            assets.add_index({"type": "persistent", "fields": ["name"]})
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


def _binds(aql: str) -> dict[str, Any]:
    return {"tenantId": _A} if "@tenantId" in aql else {}


def _rewrite(db: Any, aql: str) -> str:
    out, _, _ = inject_tenant_scope(
        db=db,
        aql=aql,
        bind_vars=_binds(aql),
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        tenant_id=_A,
        tenant_key=_A,
    )
    return out


@pytest.mark.parametrize(
    "aql",
    [
        "FOR s IN Asset RETURN s._key",
        "FOR s IN Asset FILTER s.name == 'b1' RETURN s._key",
        "FOR s IN Asset FILTER s.TENANT_HEX_ID == @tenantId OR s.name == 'b1' RETURN s._key",
        "FOR s IN Asset FILTER s.TENANT_HEX_ID == 'tenant-B-uuid' RETURN s._key",
    ],
)
def test_rewrite_scopes_to_the_tenant_and_a_second_pass_adds_nothing(db: Any, aql: str) -> None:
    once = _rewrite(db, aql)
    assert _rewrite(db, once) == once
    validate_plan(
        db=db,
        aql=once,
        bind_vars=_binds(once),
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        session=_FakeSession(),
    )
    rows = list(db.aql.execute(once, bind_vars=_binds(once)))
    assert all(_ASSETS[key] == _A for key in rows)
