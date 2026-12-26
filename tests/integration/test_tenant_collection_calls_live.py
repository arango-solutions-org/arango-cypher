"""Layer 5 refuses collection-level calls on ArangoDB.

``RETURN LENGTH(Asset)`` has no scan in its plan: EXPLAIN gives it as a
``COLLECTION_COUNT`` call inside a CalculationNode, and it counts every
document in the collection. ``COLLECTIONS()`` lists every collection and
``PREGEL_RESULT()`` reads a Pregel job's results. Each is checked against a
real EXPLAIN, after Layer 4 has rewritten it. Functions that the optimizer
turns into an index scan (``FULLTEXT``, ``WITHIN``) are checked too: Layer 4
refuses to rewrite them and the collection walk refuses them. The unit counterparts are
``TestDocumentReads`` in ``tests/test_tenant_plan_validator.py`` and
``tests/test_tenant_plan_functions.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient
from arango.exceptions import AQLQueryExplainError

from arango_cypher.tenant_ast_aql import AqlRewriteError, inject_tenant_scope
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import (
    _FakeSession,
    _global_only_manifest,
    _manifest,
    _sharding_profile,
)

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_collection_calls_it"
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
        asset = database.create_collection("Asset")
        asset.import_bulk(
            [
                {"_key": "a1", "TENANT_HEX_ID": _A, "name": "shared", "loc": [0, 0]},
                {"_key": "b1", "TENANT_HEX_ID": _B, "name": "shared", "loc": [0, 0]},
                {"_key": "b2", "TENANT_HEX_ID": _B, "name": "shared", "loc": [0, 0]},
            ]
        )
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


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
    binds = {**bind_vars, "tenantId": _A} if "@tenantId" in rewritten else bind_vars
    return rewritten, binds


def _validate(db: Any, aql: str, bind_vars: dict[str, Any], **kwargs: Any) -> None:
    validate_plan(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=kwargs.pop("manifest", _manifest()),
        sharding_profile=kwargs.pop("sharding_profile", _sharding_profile()),
        session=kwargs.pop("session", _FakeSession()),
        **kwargs,
    )


_COUNTS = [
    ("RETURN LENGTH(Asset)", {}),
    ("RETURN COUNT(Asset)", {}),
    ("RETURN LENGTH(@@c)", {"@c": "Asset"}),
    ("RETURN COLLECTION_COUNT('Asset')", {}),
    ("RETURN COLLECTION_COUNT(@n)", {"n": "Asset"}),
    ("FOR s IN Asset FILTER s.TENANT_HEX_ID == @tenantId LIMIT 1 RETURN LENGTH(Asset)", {"tenantId": _A}),
    ("LET n = (FOR i IN 1..1 RETURN LENGTH(Asset)) RETURN n[0]", {}),
]


@pytest.mark.parametrize(("aql", "bind_vars"), _COUNTS)
def test_a_whole_collection_count_is_refused_after_the_rewrite(
    db: Any, aql: str, bind_vars: dict[str, Any]
) -> None:
    # Run directly, the query counts both tenants' documents.
    assert list(db.aql.execute(aql, bind_vars=bind_vars)) == [3]

    rewritten, binds = _rewrite(db, aql, bind_vars)
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, rewritten, binds)
    assert exc_info.value.code == "COLLECTION_COUNT_CALL"


def test_a_count_through_call_is_refused(db: Any) -> None:
    aql = "RETURN CALL(@f, 'Asset')"
    assert list(db.aql.execute(aql, bind_vars={"f": "COLLECTION_COUNT"})) == [3]
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, aql, {"f": "COLLECTION_COUNT"})
    assert exc_info.value.code == "DYNAMIC_FUNCTION_CALL"


def test_the_collection_list_is_refused(db: Any) -> None:
    aql = "RETURN COLLECTIONS()"
    assert "Asset" in {c["name"] for c in next(iter(db.aql.execute(aql)))}
    rewritten, binds = _rewrite(db, aql, {})
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, rewritten, binds)
    assert exc_info.value.code == "COLLECTION_LIST_CALL"


def test_a_pregel_result_is_refused(db: Any) -> None:
    aql = "RETURN PREGEL_RESULT('1')"
    try:
        db.aql.explain(aql)
    except AQLQueryExplainError as exc:
        pytest.skip(f"this server has no PREGEL_RESULT(): {exc}")
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, aql, {})
    assert exc_info.value.code == "PREGEL_RESULT_CALL"


def test_a_count_of_the_scoped_rows_is_allowed(db: Any) -> None:
    # The supported way to count: the rows of a FOR loop, which Layer 4
    # scopes to the session tenant.
    aql = "RETURN LENGTH(FOR d IN Asset RETURN d)"
    rewritten, binds = _rewrite(db, aql, {})
    _validate(db, rewritten, binds)
    assert list(db.aql.execute(rewritten, bind_vars=binds)) == [1]


@pytest.mark.parametrize(
    ("aql", "index"),
    [
        ("RETURN FULLTEXT(Asset, 'name', 'shared')", {"type": "fulltext", "fields": ["name"]}),
        ("RETURN WITHIN(Asset, 0, 0, 100)", {"type": "geo", "fields": ["loc"], "geoJson": False}),
    ],
)
def test_an_index_function_stays_with_the_collection_walk(db: Any, aql: str, index: dict[str, Any]) -> None:
    # The optimizer turns these into an index scan of Asset with no FOR in
    # the query text, so Layer 4 has nowhere to add the tenant filter and
    # refuses; Layer 5 refuses the unscoped scan on its own.
    db.collection("Asset").add_index(index)
    assert len(next(iter(db.aql.execute(aql)))) == 3
    with pytest.raises(AqlRewriteError) as rewrite_info:
        _rewrite(db, aql, {})
    assert rewrite_info.value.code == "REWRITE_SITE_NOT_FOUND"
    with pytest.raises(TenantScopeViolation):
        _validate(db, aql, {})


def test_a_schema_without_tenant_data_allows_it(db: Any) -> None:
    _validate(
        db,
        "RETURN LENGTH(Asset)",
        {},
        manifest=_global_only_manifest(),
        sharding_profile={},
        collection_to_entity={"Asset": "ORG"},
        session=_FakeSession(tenant_id=None, tenant_key=None),
    )


def test_an_admin_bypass_allows_it(db: Any) -> None:
    _validate(
        db,
        "RETURN LENGTH(Asset)",
        {},
        session=_FakeSession(is_admin=True),
        admin_bypass=True,
        bypass_reason="INCIDENT-42 cross-tenant audit",
    )
