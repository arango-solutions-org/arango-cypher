"""``POST /explain`` and ``POST /aql-profile`` for a tenant-bound session on ArangoDB.

Tenant A's session is shown the plan of the query it would run — the Layer 4
rewrite, certified by Layer 5 — without the size estimates, and the profile of
its run without the scan counts: both count tenant B's employees too. An
unbound session still sees them. The unit counterpart is
``tests/test_service_tenant_counts.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from arango import ArangoClient
from fastapi.testclient import TestClient

from arango_cypher.service.safe_exec import PLAN_ESTIMATE_FIELDS, SCAN_COUNT_FIELDS, safe_explain_aql
from arango_cypher.tenant_plan_validator import TenantScopeViolation
from tests.helpers.service_reload import fresh_service
from tests.test_service_tenant_counts import MAPPING

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_counts_it"
_A = "tenant-A"
_B = "tenant-B"
_CYPHER = "MATCH (e:Employee) RETURN e.name AS name"


@pytest.fixture(scope="module", params=["scan", "index"])
def db(request: pytest.FixtureRequest) -> Iterator[Any]:
    """Tenant A has one employee and tenant B fifty; ``index`` indexes ``tenant_id``."""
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
        employees = database.create_collection("Employee")
        employees.import_bulk(
            [{"_key": "a1", "tenant_id": _A, "name": "alice"}]
            + [{"_key": f"b{i}", "tenant_id": _B, "name": f"bob{i}"} for i in range(50)]
        )
        if request.param == "index":
            employees.add_index({"type": "persistent", "fields": ["tenant_id"]})
        database.create_collection("EMPLOYS", edge=True)
        database.tenant_index = request.param == "index"
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


def _client(db: Any, *, tenant_id: str | None = None) -> tuple[TestClient, str]:
    svc = fresh_service()
    token = f"tenant-counts-it-{tenant_id or 'unbound'}"
    session = svc._Session(token=token, db=db, client=None)
    session.tenant_id = tenant_id
    session.tenant_key = tenant_id
    svc._sessions[token] = session
    return TestClient(svc.app), token


def _estimate_fields(value: Any) -> set[str]:
    if isinstance(value, dict):
        found = {k for k in value if k in PLAN_ESTIMATE_FIELDS}
        for v in value.values():
            found |= _estimate_fields(v)
        return found
    if isinstance(value, list):
        return set().union(*(_estimate_fields(v) for v in value)) if value else set()
    return set()


def _explain(db: Any, *, tenant_id: str | None) -> dict[str, Any]:
    client, token = _client(db, tenant_id=tenant_id)
    resp = client.post(
        "/explain", json={"cypher": _CYPHER, "mapping": MAPPING}, headers={"X-Arango-Session": token}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_an_unbound_session_sees_the_estimates(db: Any) -> None:
    body = _explain(db, tenant_id=None)
    assert {"estimatedCost", "estimatedNrItems"} <= _estimate_fields(body["plan"])
    assert body["tenantRewritesAql"] == []


def test_a_tenant_bound_session_sees_its_scoped_plan_without_estimates(db: Any) -> None:
    body = _explain(db, tenant_id=_A)

    assert _estimate_fields(body["plan"]) == set()
    raw = db.aql.explain(body["aql"], bind_vars=body["bind_vars"])
    expected = PLAN_ESTIMATE_FIELDS if db.tenant_index else {"estimatedCost", "estimatedNrItems"}
    assert expected <= _estimate_fields(raw), "ArangoDB's own plan carries the estimates withheld"
    assert body["plan"]["nodes"], "the plan itself is still served"
    assert body["tenantRewritesAql"]
    assert "@tenantId" in body["aql"]
    assert body["bind_vars"]["tenantId"] == _A
    rows = list(db.aql.execute(body["aql"], bind_vars=body["bind_vars"]))
    assert rows in (["alice"], [{"name": "alice"}]), "the explained query reads tenant A only"


def test_a_query_layer_5_refuses_is_refused_before_it_is_planned(db: Any) -> None:
    session = SimpleNamespace(token="tenant-counts-it-raw", tenant_id=_A, tenant_key=_A, is_admin=False)
    with pytest.raises(TenantScopeViolation) as exc_info:
        safe_explain_aql(
            db=db, aql="FOR e IN Employee RETURN e.name", bind_vars={}, session=session, mapping_dict=MAPPING
        )
    assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"


def test_statistics_refuse_a_tenant_bound_session(db: Any) -> None:
    client, token = _client(db, tenant_id=_A)
    resp = client.get("/schema/statistics", headers={"X-Arango-Session": token})
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "UNSCOPED_STATISTICS"


def _profile(db: Any, *, tenant_id: str | None) -> dict[str, Any]:
    client, token = _client(db, tenant_id=tenant_id)
    resp = client.post(
        "/aql-profile", json={"cypher": _CYPHER, "mapping": MAPPING}, headers={"X-Arango-Session": token}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_a_tenant_bound_profile_has_no_scan_counts(db: Any) -> None:
    body = _profile(db, tenant_id=_A)
    assert body["results"] in (["alice"], [{"name": "alice"}])
    assert not SCAN_COUNT_FIELDS & set(body["statistics"])
    assert "execution_time" in body["statistics"]

    # Run directly, the same scoped query scans tenant B's fifty employees too
    # unless an index on the tenant field narrows the read: the counts
    # withheld above would have given that number away.
    cursor = db.aql.execute(body["aql"], bind_vars=body["bind_vars"])
    stats = cursor.statistics()
    assert stats["scanned_full"] + stats["scanned_index"] == (1 if db.tenant_index else 51)
