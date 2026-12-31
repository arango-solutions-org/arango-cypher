"""Both tenant layers refuse the service's own collections on ArangoDB.

The schema cache and the mined-examples collection live in the customer
database beside the data. Layer 4 refuses them as collections the manifest
does not know; Layer 5 refuses them by name against a real EXPLAIN, so the
refusal does not rest on Layer 4 alone (a mapping can tag a collection
``satellite``, which Layer 4 and the Layer 5 walk both pass). The unit
counterpart is ``tests/test_tenant_plan_service_collections.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.query_mining.store import DEFAULT_COLLECTION as EXAMPLES_COLLECTION
from arango_cypher.schema_cache import DEFAULT_CACHE_COLLECTION
from arango_cypher.tenant_ast_aql import AqlRewriteError, inject_tenant_scope
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import _FakeSession, _manifest, _sharding_profile

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_service_colls_it"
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
                {"_key": "a1", "TENANT_HEX_ID": _A, "name": "mine"},
                {"_key": "b1", "TENANT_HEX_ID": _B, "name": "theirs"},
            ]
        )
        database.create_collection(DEFAULT_CACHE_COLLECTION).insert({"_key": "default", "bundle": {"x": 1}})
        database.create_collection(EXAMPLES_COLLECTION).insert({"_key": "e1", "cypher": "MATCH (n) RETURN n"})
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


def _rewrite(db: Any, aql: str, bind_vars: dict[str, Any]) -> None:
    inject_tenant_scope(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        tenant_id=_A,
        tenant_key=_A,
    )


def _validate(db: Any, aql: str, bind_vars: dict[str, Any], sharding_profile: dict[str, Any]) -> None:
    validate_plan(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=_manifest(),
        sharding_profile=sharding_profile,
        session=_FakeSession(),
    )


def _tagged_satellite(collection: str) -> dict[str, Any]:
    profile = dict(_sharding_profile())
    profile["members"] = {**(profile.get("members") or {}), collection: {"kind": "satellite"}}
    return profile


_READS = [
    (f"FOR d IN {DEFAULT_CACHE_COLLECTION} RETURN d", {}, DEFAULT_CACHE_COLLECTION),
    ("FOR d IN @@c RETURN d", {"@c": DEFAULT_CACHE_COLLECTION}, DEFAULT_CACHE_COLLECTION),
    (f"FOR d IN {EXAMPLES_COLLECTION} RETURN d.cypher", {}, EXAMPLES_COLLECTION),
    (
        f"LET s = (FOR d IN {DEFAULT_CACHE_COLLECTION} FILTER d._key == 'default' RETURN d) RETURN s",
        {},
        DEFAULT_CACHE_COLLECTION,
    ),
]


@pytest.mark.parametrize(("aql", "bind_vars", "collection"), _READS)
def test_layer4_refuses_a_service_collection(
    db: Any, aql: str, bind_vars: dict[str, Any], collection: str
) -> None:
    # Run directly, the query reads the collection.
    assert list(db.aql.execute(aql, bind_vars=bind_vars))
    with pytest.raises(AqlRewriteError) as exc_info:
        _rewrite(db, aql, bind_vars)
    assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_ACCESS"
    assert collection in str(exc_info.value)


@pytest.mark.parametrize(("aql", "bind_vars", "collection"), _READS)
def test_layer5_refuses_a_service_collection_on_its_own(
    db: Any, aql: str, bind_vars: dict[str, Any], collection: str
) -> None:
    for profile in (_sharding_profile(), _tagged_satellite(collection)):
        with pytest.raises(TenantScopeViolation) as exc_info:
            _validate(db, aql, bind_vars, profile)
        assert exc_info.value.code == "SERVICE_COLLECTION_ACCESS"
        assert collection in str(exc_info.value)


def test_a_satellite_tagged_ordinary_collection_still_passes_layer5(db: Any) -> None:
    db.create_collection("Lookup").insert({"_key": "k"})
    try:
        _validate(db, "FOR d IN Lookup RETURN d", {}, _tagged_satellite("Lookup"))
    finally:
        db.delete_collection("Lookup")
