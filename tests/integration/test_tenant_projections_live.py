"""Filters over attributes ArangoDB 3.12 loads, checked on real plans.

When 3.12 does not fuse a FILTER into the scan, as for an ``OR`` over two
indexed properties, it compares a variable the scan loaded the attribute into,
and it may fetch the document after the index lookup. Layers 4 and 5 read both
as ``<var>.<tenant field>`` (``tenant_plan_projections``). 3.11 plans the same
queries the older way, so the suite runs on both.

A query Layer 5 accepts is run twice, with another tenant's documents and
without: the answers must be equal. The unit counterparts are in
``tests/test_tenant_plan_projections.py``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.tenant_ast_aql import inject_tenant_scope
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import _FakeSession, _manifest, _sharding_profile

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_projections_it"
_A = "tenant-A-uuid"
_B = "tenant-B-uuid"


def _documents(tenant: str, prefix: str, count: int) -> list[dict[str, Any]]:
    return [
        {
            "_key": f"{prefix}{i:02}",
            "TENANT_HEX_ID": tenant,
            "name": f"n{i % 4}",
            "serial": i % 9,
            "owner": {"TENANT_HEX_ID": _A},
        }
        for i in range(count)
    ]


@pytest.fixture(scope="module", params=["no index", "name and serial", "tenant, name and serial"])
def dbs(request: pytest.FixtureRequest) -> Iterator[tuple[Any, Any]]:
    """The same database with both tenants' documents, and with tenant A's only."""
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("RUN_INTEGRATION=1 required")
    user = os.environ.get("ARANGO_USER", "root")
    password = os.environ.get("ARANGO_PASS", "openSesame")
    client = ArangoClient(hosts=os.environ.get("ARANGO_URL", "http://localhost:8529"))
    sys_db = client.db("_system", username=user, password=password)
    indexed = {"no index": [], "name and serial": ["name", "serial"]}.get(
        request.param, ["TENANT_HEX_ID", "name", "serial"]
    )
    names = [f"{_DB}_both", f"{_DB}_one"]
    try:
        opened = []
        for name in names:
            if sys_db.has_database(name):
                sys_db.delete_database(name)
            sys_db.create_database(name)
            database = client.db(name, username=user, password=password)
            for collection in ("Asset", "Employee"):
                created = database.create_collection(collection)
                if name == names[0]:  # first, so an unscoped LIMIT meets them
                    created.import_bulk(_documents(_B, "b", 60))
                created.import_bulk(_documents(_A, "a", 40))
                for field in indexed:
                    created.add_index({"type": "persistent", "fields": [field]})
            opened.append(database)
        yield opened[0], opened[1]
    finally:
        for name in names:
            if sys_db.has_database(name):
                sys_db.delete_database(name)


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


def _validate(db: Any, aql: str) -> None:
    validate_plan(
        db=db,
        aql=aql,
        bind_vars=_binds(aql),
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        session=_FakeSession(),
    )


def _rows(db: Any, aql: str) -> list[str]:
    return sorted(json.dumps(row, sort_keys=True) for row in db.aql.execute(aql, bind_vars=_binds(aql)))


_EITHER = "FILTER s.name == 'n1' OR s.serial == 3"

_QUERIES = [
    f"FOR s IN Asset {_EITHER} RETURN s._key",
    f"FOR s IN Asset {_EITHER} RETURN UNSET(s, '_id', '_rev')",
    f"FOR s IN Asset {_EITHER} SORT s.name, s._key LIMIT 7 RETURN s._key",
    f"FOR s IN Asset {_EITHER} COLLECT WITH COUNT INTO n RETURN n",
    f"FOR s IN Asset {_EITHER} FOR e IN Employee FILTER e.name == s.name RETURN [s._key, e._key]",
    "FOR s IN Asset FILTER s.serial > 3 FOR e IN Employee FILTER e.name == s.name OR e.serial == 4 "
    "RETURN [s._key, e._key]",
    "FOR s IN Asset FILTER s.TENANT_HEX_ID == @tenantId OR s.name == 'n1' RETURN s._key",
]


@pytest.mark.parametrize("aql", _QUERIES)
def test_a_scoped_query_is_accepted_and_reads_one_tenant(dbs: tuple[Any, Any], aql: str) -> None:
    both, one = dbs
    scoped = _rewrite(both, aql)
    assert _rewrite(both, scoped) == scoped
    _validate(both, scoped)
    rows = _rows(both, scoped)
    assert rows
    assert rows == _rows(one, scoped)


_UNSCOPED = [
    f"FOR s IN Asset {_EITHER} RETURN s._key",
    "FOR s IN Asset FILTER s.TENANT_HEX_ID == @tenantId OR s.name == 'n1' RETURN s._key",
    "FOR s IN Asset FILTER s.name == 'n1' OR s.serial == 3 FILTER s.owner.TENANT_HEX_ID == @tenantId "
    "RETURN s._key",
    "FOR s IN Asset FILTER s.name == 'n1' OR s.serial == 3 FILTER s.TENANT_HEX_ID == 'tenant-B-uuid' "
    "RETURN s._key",
    "FOR s IN Asset FILTER s.TENANT_HEX_ID == @tenantId "
    "FOR e IN Employee FILTER s.TENANT_HEX_ID == @tenantId AND (e.name == s.name OR e.serial == s.serial) "
    "RETURN [s._key, e._key]",
    "FOR x IN (FOR s IN Asset FILTER s.TENANT_HEX_ID == @tenantId RETURN s) "
    "FOR s IN Asset FILTER x.TENANT_HEX_ID == @tenantId AND (s.name == x.name OR s.serial == x.serial) "
    "RETURN s._key",
]


@pytest.mark.parametrize("aql", _UNSCOPED)
def test_an_unscoped_query_is_refused(dbs: tuple[Any, Any], aql: str) -> None:
    both, one = dbs
    assert _rows(both, aql) != _rows(one, aql), "the query reads another tenant's documents"
    with pytest.raises(TenantScopeViolation):
        _validate(both, aql)
