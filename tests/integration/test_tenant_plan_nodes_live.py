"""Layer 5 refuses plan nodes it does not check, on ArangoDB.

A write can name its document by key, so its plan has no scan for Layer 5
to check: ``UPDATE 'b1' WITH {} IN Asset RETURN OLD`` reads another tenant's
document. Writes, path searches (``SHORTEST_PATH``, ``K_SHORTEST_PATHS``,
``K_PATHS``) and views are refused in a schema with tenant data
(``UNCHECKED_PLAN_NODE``), whatever Layer 4 did first. On 3.12 a join of two
index lookups is one ``JoinNode``; each lookup is checked as the IndexNode it
replaces, and Layer 4 scopes an unscoped one. The unit counterparts are in
``tests/test_tenant_plan_nodes.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.tenant_ast_aql import AqlRewriteError, inject_tenant_scope
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import (
    _FakeSession,
    _global_only_manifest,
    _manifest,
    _sharding_profile,
)

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_plan_nodes_it"
_A = "tenant-A-uuid"
_B = "tenant-B-uuid"
_BIND = {"tenantId": _A}


def _fresh_database(client: Any, user: str, password: str) -> tuple[Any, Any]:
    sys_db = client.db("_system", username=user, password=password)
    if sys_db.has_database(_DB):
        sys_db.delete_database(_DB)
    sys_db.create_database(_DB)
    return sys_db, client.db(_DB, username=user, password=password)


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("RUN_INTEGRATION=1 required")
    user = os.environ.get("ARANGO_USER", "root")
    password = os.environ.get("ARANGO_PASS", "openSesame")
    client = ArangoClient(hosts=os.environ.get("ARANGO_URL", "http://localhost:8529"))
    sys_db, database = _fresh_database(client, user, password)
    try:
        database.create_collection("Asset").import_bulk(
            [
                {"_key": "a1", "TENANT_HEX_ID": _A, "name": "alpha"},
                {"_key": "b1", "TENANT_HEX_ID": _B, "name": "secret-b"},
            ]
        )
        database.create_collection("TENANTOWNSASSET", edge=True).insert(
            {"_from": "Asset/a1", "_to": "Asset/b1"}
        )
        database.create_arangosearch_view(
            "AssetView", properties={"links": {"Asset": {"includeAllFields": True}}}
        )
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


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


def _plan_types(db: Any, aql: str, bind_vars: dict[str, Any]) -> list[str]:
    return [n["type"] for n in db.aql.explain(aql, bind_vars=bind_vars)["nodes"]]


def test_a_write_by_key_reads_another_tenants_document_when_run_directly(db: Any) -> None:
    aql = "UPDATE 'b1' WITH {} IN Asset RETURN OLD.name"
    assert list(db.aql.execute(aql)) == ["secret-b"]


_UNCHECKED = [
    ("UPDATE 'b1' WITH {} IN Asset RETURN OLD.name", "UpdateNode"),
    ("REPLACE 'b1' WITH {TENANT_HEX_ID: @tenantId} IN Asset", "ReplaceNode"),
    ("REMOVE 'b1' IN Asset", "RemoveNode"),
    ("INSERT {TENANT_HEX_ID: @tenantId} INTO Asset", "InsertNode"),
    ("UPSERT {name: 'x'} INSERT {TENANT_HEX_ID: @tenantId} UPDATE {} IN Asset", "UpsertNode"),
    ("FOR d IN Asset FILTER d.TENANT_HEX_ID == @tenantId UPDATE d WITH {seen: true} IN Asset", "UpdateNode"),
    ("FOR p IN OUTBOUND SHORTEST_PATH 'Asset/a1' TO 'Asset/b1' TENANTOWNSASSET RETURN p", "ShortestPathNode"),
    (
        "FOR p IN OUTBOUND K_SHORTEST_PATHS 'Asset/a1' TO 'Asset/b1' TENANTOWNSASSET RETURN p",
        "EnumeratePathsNode",
    ),
    (
        "FOR p IN 1..2 OUTBOUND K_PATHS 'Asset/a1' TO 'Asset/b1' TENANTOWNSASSET RETURN p",
        "EnumeratePathsNode",
    ),
    ("FOR d IN AssetView SEARCH d.name == 'secret-b' RETURN d.name", "EnumerateViewNode"),
]


def _binds(aql: str) -> dict[str, Any]:
    return dict(_BIND) if "@tenantId" in aql else {}


@pytest.mark.parametrize(("aql", "node_type"), _UNCHECKED)
def test_a_node_layer5_does_not_check_is_refused(db: Any, aql: str, node_type: str) -> None:
    assert node_type in _plan_types(db, aql, _binds(aql))
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, aql, _binds(aql))
    assert exc_info.value.code == "UNCHECKED_PLAN_NODE"
    assert node_type in str(exc_info.value)


@pytest.mark.parametrize(("aql", "node_type"), _UNCHECKED)
def test_it_is_refused_after_layer4_too(db: Any, aql: str, node_type: str) -> None:
    try:
        rewritten, _, _ = inject_tenant_scope(
            db=db,
            aql=aql,
            bind_vars=_binds(aql),
            manifest=_manifest(),
            sharding_profile=_sharding_profile(),
            tenant_id=_A,
            tenant_key=_A,
        )
    except AqlRewriteError:
        return  # Layer 4 refused it first.
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, rewritten, _binds(rewritten))
    assert exc_info.value.code in {"UNCHECKED_PLAN_NODE", "INDEX_MISSING_TENANT_PREDICATE"}


def test_a_schema_without_tenant_data_still_allows_writes(db: Any) -> None:
    _validate(
        db,
        "UPDATE 'b1' WITH {} IN Asset RETURN OLD.name",
        {},
        manifest=_global_only_manifest(),
        sharding_profile={},
        collection_to_entity={"Asset": "ORG"},
        session=_FakeSession(tenant_id=None, tenant_key=None),
    )


def test_a_scoped_read_is_still_accepted(db: Any) -> None:
    aql = "FOR d IN Asset FILTER d.TENANT_HEX_ID == @tenantId RETURN d.name"
    _validate(db, aql, _BIND)
    assert list(db.aql.execute(aql, bind_vars=_BIND)) == ["alpha"]


# ---------------------------------------------------------------------------
# 3.12: a join of two index lookups is one JoinNode
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def db312(arango_vector_server: tuple[Any, str, str]) -> Iterator[Any]:
    client, user, password = arango_vector_server
    sys_db, database = _fresh_database(client, user, password)
    try:
        for name in ("Asset", "Employee"):
            coll = database.create_collection(name)
            coll.add_index({"type": "persistent", "fields": ["TENANT_HEX_ID", "x"]})
            coll.add_index({"type": "persistent", "fields": ["x"]})
            coll.import_bulk(
                [{"_key": f"{t[7]}{i}", "TENANT_HEX_ID": t, "x": i} for t in (_A, _B) for i in range(20)]
            )
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


_SCOPED_JOIN = (
    "FOR a IN Asset FILTER a.TENANT_HEX_ID == @tenantId "
    "FOR b IN Employee FILTER b.TENANT_HEX_ID == @tenantId AND b.x == a.x RETURN b._key"
)
_HALF_SCOPED_JOIN = (
    "FOR a IN Asset FILTER a.TENANT_HEX_ID == @tenantId FOR b IN Employee FILTER b.x == a.x RETURN b._key"
)


def test_a_join_with_both_lookups_scoped_is_accepted(db312: Any) -> None:
    assert "JoinNode" in _plan_types(db312, _SCOPED_JOIN, _BIND)
    _validate(db312, _SCOPED_JOIN, _BIND)
    rows = list(db312.aql.execute(_SCOPED_JOIN, bind_vars=_BIND))
    assert len(rows) == 20 and all(r.startswith("A") for r in rows)


def test_a_join_with_an_unscoped_lookup_is_refused(db312: Any) -> None:
    assert "JoinNode" in _plan_types(db312, _HALF_SCOPED_JOIN, _BIND)
    # Run directly, it pairs tenant A's assets with tenant B's employees too.
    assert any(r.startswith("B") for r in db312.aql.execute(_HALF_SCOPED_JOIN, bind_vars=_BIND))
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db312, _HALF_SCOPED_JOIN, _BIND)
    assert exc_info.value.code == "INDEX_MISSING_TENANT_PREDICATE"


def test_layer4_scopes_the_unscoped_lookup_in_a_join(db312: Any) -> None:
    rewritten, _, changes = inject_tenant_scope(
        db=db312,
        aql=_HALF_SCOPED_JOIN,
        bind_vars=_BIND,
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        tenant_id=_A,
        tenant_key=_A,
    )
    assert len(changes) == 1
    _validate(db312, rewritten, _BIND)
    rows = list(db312.aql.execute(rewritten, bind_vars=_BIND))
    assert len(rows) == 20 and all(r.startswith("A") for r in rows)
