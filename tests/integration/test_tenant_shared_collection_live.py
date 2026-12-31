"""A shared LPG collection is tenant-scoped whatever order the mapping lists, on ArangoDB.

One ``nodes`` collection holds tenant A's and tenant B's employees and a
country. For every order of the mapping's entities, an unscoped read of the
employees is refused by Layer 5 alone, and after the Layer 4 rewrite returns
tenant A's employee only — through the same ``safe_exec`` adapters the
execute routes call. A lookup by the session tenant's key is refused: only
the tenant root's own collection may be read by the tenant key. The unit counterpart is
``tests/test_tenant_shared_collection.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from itertools import permutations
from types import SimpleNamespace
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.service.safe_exec import apply_layer4_rewrite, safe_execute_aql
from arango_cypher.tenant_plan_validator import TenantScopeViolation
from tests.test_tenant_shared_collection import lpg_mapping

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_shared_collection_it"
_A = "tenant-A"
_B = "tenant-B"
_AQL = "FOR n IN nodes FILTER n.type == 'Employee' SORT n.name RETURN n.name"
_KEY_AQL = "FOR n IN nodes FILTER n._key == @tenantKey RETURN n.name"
_SESSION = SimpleNamespace(token="session-A-live", tenant_id=_A, tenant_key=_A, is_admin=False)
_ORDERS = list(permutations(("Tenant", "Employee", "Country")))


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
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
        database.create_collection("nodes").import_bulk(
            [
                {"_key": _A, "type": "Tenant", "name": "Tenant A"},
                {"_key": _B, "type": "Tenant", "name": "Tenant B"},
                {"_key": "e1", "type": "Employee", "tenant_id": _A, "name": "alice"},
                {"_key": "e2", "type": "Employee", "tenant_id": _B, "name": "bob"},
                {"_key": "c1", "type": "Country", "name": "Norway"},
            ]
        )
        database.create_collection("edges", edge=True)
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


def _ids(order: tuple[str, ...]) -> str:
    return "-".join(order)


def test_run_directly_the_query_reads_both_tenants(db: Any) -> None:
    assert list(db.aql.execute(_AQL)) == ["alice", "bob"]


@pytest.mark.parametrize("order", _ORDERS, ids=_ids)
def test_layer_5_refuses_the_unscoped_read_in_any_order(db: Any, order: tuple[str, ...]) -> None:
    with pytest.raises(TenantScopeViolation) as exc_info:
        safe_execute_aql(db=db, aql=_AQL, bind_vars={}, session=_SESSION, mapping_dict=lpg_mapping(order))
    assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"


@pytest.mark.parametrize("order", _ORDERS, ids=_ids)
def test_after_layer_4_it_returns_the_sessions_tenant_only_in_any_order(
    db: Any, order: tuple[str, ...]
) -> None:
    mapping = lpg_mapping(order)
    aql, bind_vars, changes = apply_layer4_rewrite(
        db=db, aql=_AQL, bind_vars={}, session=_SESSION, mapping_dict=mapping
    )
    assert changes, "Layer 4 must inject the tenant FILTER"

    cursor, _ = safe_execute_aql(db=db, aql=aql, bind_vars=bind_vars, session=_SESSION, mapping_dict=mapping)
    assert list(cursor) == ["alice"]


@pytest.mark.parametrize("order", _ORDERS, ids=_ids)
def test_a_lookup_by_the_tenant_key_is_refused_in_any_order(db: Any, order: tuple[str, ...]) -> None:
    # The collection holds tenant-scoped rows, and a row whose _key equals
    # the tenant key may belong to any tenant.
    with pytest.raises(TenantScopeViolation) as exc_info:
        safe_execute_aql(db=db, aql=_KEY_AQL, bind_vars={}, session=_SESSION, mapping_dict=lpg_mapping(order))
    assert exc_info.value.code == "INDEX_MISSING_TENANT_PREDICATE"
