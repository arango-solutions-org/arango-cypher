"""Only a FILTER directly after a scan scopes it, on ArangoDB.

A tenant test the plan computes but does not filter on (``LET m = <test>
FILTER NOT m SORT m``), a FILTER behind a ``SORT … LIMIT`` and a FILTER
inside a subquery all leave a calculation with the tenant test in a real
EXPLAIN, and none of them keeps another tenant's rows out. Each is run
directly (it reads the other tenant's data), through Layer 5 alone (it is
refused) and through Layer 4 then Layer 5 (it gets the tenant FILTER and
returns tenant A's rows only). The unit counterparts are
``TestOnlyAFilterDirectlyAfterTheAccessScopesIt`` in
``tests/test_tenant_plan_validator.py`` and ``TestAlreadyScopedAsLayer5ReadsIt``
in ``tests/test_tenant_ast_aql.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.tenant_ast_aql import inject_tenant_scope
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import _FakeSession, _manifest, _sharding_profile

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_filter_scope_it"
_A = "tenant-A-uuid"
_B = "tenant-B-uuid"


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
        database.create_collection("Asset").import_bulk(
            [
                {"_key": "a1", "TENANT_HEX_ID": _A, "name": "alpha"},
                {"_key": "b1", "TENANT_HEX_ID": _B, "name": "zulu"},
            ]
        )
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


def _validate(db: Any, aql: str, bind_vars: dict[str, Any]) -> None:
    validate_plan(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        session=_FakeSession(),
    )


def _rewrite(db: Any, aql: str, bind_vars: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    rewritten, _, _ = inject_tenant_scope(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        tenant_id=_A,
        tenant_key=_A,
    )
    return rewritten, {**bind_vars, "tenantId": _A}


_BIND = {"tenantId": _A}

# (query, what it returns run directly, what it returns after Layer 4)
_UNSCOPED = [
    pytest.param(
        "FOR o IN Asset LET mine = o.TENANT_HEX_ID == @tenantId FILTER NOT mine SORT mine RETURN o.name",
        ["zulu"],
        [],
        id="negated-test",
    ),
    pytest.param(
        # Run directly, the empty answer says the top row is another tenant's.
        "FOR o IN Asset SORT o.name DESC LIMIT 1 FILTER o.TENANT_HEX_ID == @tenantId RETURN o.name",
        [],
        ["alpha"],
        id="filter-behind-limit",
    ),
    pytest.param(
        "FOR o IN Asset LET k = (FILTER o.TENANT_HEX_ID == @tenantId RETURN 1) SORT o.name RETURN [o.name, k]",
        [["alpha", [1]], ["zulu", []]],
        [["alpha", [1]]],
        id="filter-in-subquery",
    ),
]


@pytest.mark.parametrize(("aql", "direct", "scoped"), _UNSCOPED)
def test_a_tenant_test_that_does_not_filter_the_scan_is_refused(
    db: Any, aql: str, direct: list[Any], scoped: list[Any]
) -> None:
    assert list(db.aql.execute(aql, bind_vars=_BIND)) == direct
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, aql, _BIND)
    assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"


@pytest.mark.parametrize(("aql", "direct", "scoped"), _UNSCOPED)
def test_layer4_scopes_it_and_layer5_then_accepts(
    db: Any, aql: str, direct: list[Any], scoped: list[Any]
) -> None:
    rewritten, binds = _rewrite(db, aql, _BIND)
    assert rewritten != aql
    _validate(db, rewritten, binds)
    assert list(db.aql.execute(rewritten, bind_vars=binds)) == scoped


@pytest.mark.parametrize(
    "aql",
    [
        "FOR o IN Asset FILTER o.TENANT_HEX_ID == @tenantId RETURN o.name",
        # The optimizer fuses the FILTER into the scan and keeps ``mine`` for the SORT.
        "FOR o IN Asset LET mine = o.TENANT_HEX_ID == @tenantId FILTER mine SORT mine RETURN o.name",
    ],
    ids=["filter", "filter-on-a-let"],
)
def test_a_scan_filtered_on_the_tenant_is_accepted_as_written(db: Any, aql: str) -> None:
    _validate(db, aql, _BIND)
    rewritten, _ = _rewrite(db, aql, _BIND)
    assert rewritten == aql
    assert list(db.aql.execute(aql, bind_vars=_BIND)) == ["alpha"]
