"""A tenant-bound session reads its own tenant document, on ArangoDB.

``POST /execute`` runs ``MATCH (t:Tenant {_key: $tenantKey})`` — the shape
Layer 3 writes for the tenant root — through Layers 4–6. ArangoDB resolves
``@tenantKey`` in the plan it returns, so Layer 5 plans it as a sentinel to
tell the session's key from a literal one. A read of another tenant's
document, or of every tenant's, is refused. The unit counterparts are in
``tests/test_tenant_plan_validator.py`` (``TestIndexNode``).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from arango import ArangoClient
from fastapi.testclient import TestClient

from arango_cypher.service.safe_exec import _build_validator_inputs
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.helpers.service_reload import fresh_service

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_root_it"
_A = "tenant-A"
_B = "tenant-B"

MAPPING: dict[str, Any] = {
    "conceptualSchema": {
        "entities": [
            {"name": "Tenant", "labels": ["Tenant"], "properties": [{"name": "name"}]},
            {
                "name": "Employee",
                "labels": ["Employee"],
                "properties": [{"name": "tenant_id"}, {"name": "name"}],
            },
        ],
        "relationships": [
            {"type": "EMPLOYS", "fromEntity": "Tenant", "toEntity": "Employee", "properties": []}
        ],
    },
    "physicalMapping": {
        "entities": {
            "Tenant": {"style": "COLLECTION", "collectionName": "Tenant"},
            "Employee": {"style": "COLLECTION", "collectionName": "Employee"},
        },
        "relationships": {"EMPLOYS": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "EMPLOYS"}},
    },
}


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
        database.create_collection("Tenant").import_bulk(
            [{"_key": _A, "name": "Tenant A"}, {"_key": _B, "name": "Tenant B"}]
        )
        database.create_collection("Employee").import_bulk(
            [
                {"_key": "e1", "tenant_id": _A, "name": "alice"},
                {"_key": "e2", "tenant_id": _B, "name": "bob"},
            ]
        )
        database.create_collection("EMPLOYS", edge=True).import_bulk(
            [
                {"_from": f"Tenant/{_A}", "_to": "Employee/e1"},
                {"_from": f"Tenant/{_B}", "_to": "Employee/e2"},
            ]
        )
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


def _execute(db: Any, cypher: str, params: dict[str, Any] | None = None) -> Any:
    svc = fresh_service()
    token = "tenant-root-it-token"
    session = svc._Session(token=token, db=db, client=None)
    session.tenant_id = _A
    session.tenant_key = _A
    svc._sessions[token] = session
    return TestClient(svc.app).post(
        "/execute",
        json={"cypher": cypher, "params": params or {}, "mapping": MAPPING},
        headers={"X-Arango-Session": token},
    )


def _names(resp: Any) -> list[Any]:
    assert resp.status_code == 200, resp.text
    return [row["name"] if isinstance(row, dict) else row for row in resp.json()["results"]]


def test_the_session_reads_its_own_tenant_document(db: Any) -> None:
    resp = _execute(db, "MATCH (t:Tenant {_key: $tenantKey}) RETURN t.name AS name", {"tenantKey": _A})
    assert _names(resp) == ["Tenant A"]


def test_the_sessions_key_wins_over_the_callers(db: Any) -> None:
    resp = _execute(db, "MATCH (t:Tenant {_key: $tenantKey}) RETURN t.name AS name", {"tenantKey": _B})
    assert _names(resp) == ["Tenant A"]
    assert resp.json()["bind_vars"]["tenantKey"] == _A


@pytest.mark.parametrize(
    "cypher",
    [
        "MATCH (t:Tenant) RETURN t.name AS name",
        f"MATCH (t:Tenant {{_key: '{_B}'}}) RETURN t.name AS name",
        f"MATCH (t:Tenant {{_key: '{_A}'}}) RETURN t.name AS name",
    ],
    ids=["every-tenant", "literal-other-key", "literal-own-key"],
)
def test_a_read_not_keyed_by_the_session_bind_is_refused(db: Any, cypher: str) -> None:
    resp = _execute(db, cypher)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "TENANT_ROOT_UNCONSTRAINED"


def test_a_tenant_key_bind_other_than_the_sessions_is_refused(db: Any) -> None:
    manifest, sharding_profile, coll_to_entity = _build_validator_inputs(MAPPING)
    session = SimpleNamespace(token="tenant-root-it-raw", tenant_id=_A, tenant_key=_A, is_admin=False)
    with pytest.raises(TenantScopeViolation) as exc_info:
        validate_plan(
            db=db,
            aql="FOR t IN Tenant FILTER t._key == @tenantKey RETURN t.name",
            bind_vars={"tenantKey": _B},
            manifest=manifest,
            sharding_profile=sharding_profile,
            collection_to_entity=coll_to_entity,
            session=session,
        )
    assert exc_info.value.code == "TENANT_BIND_MISMATCH"


def test_a_traversal_from_the_tenant_root_stops_at_the_root(db: Any) -> None:
    # Layer 4's PRUNE tests the start vertex too, and the tenant document
    # has no tenant field, so the traversal stops at its start, as it does
    # at a start in global data (docs/multitenant_prd.md §7.2).
    resp = _execute(
        db,
        "MATCH (t:Tenant {_key: $tenantKey})-[:EMPLOYS]->(e:Employee) RETURN e.name AS name",
        {"tenantKey": _A},
    )
    assert _names(resp) == []
    assert "PRUNE e.tenant_id != @tenantId" in resp.json()["aql"]
