"""A tenant-bound session is not shown counts that cover every tenant's documents.

``POST /explain`` gives such a session the plan of the query it would run —
the Layer 4 rewrite, certified by Layer 5 through ``safe_explain_aql`` — with
the plan's size estimates withheld. ``GET /schema/statistics`` refuses it, and
``GET /schema/introspect`` serves it the schema without document or edge
counts, and ``POST /aql-profile`` returns its execution statistics without the
scan counts (docs/multitenant_prd.md §9.4). An unbound session is unaffected. The
live counterpart is ``tests/integration/test_tenant_counts_live.py``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from arango import ArangoClient
from arango.aql import AQL
from arango.cursor import Cursor
from arango.database import StandardDatabase
from arango_query_core import MappingBundle, MappingSource
from fastapi.testclient import TestClient

from arango_cypher.service import _get_session, _Session, app, safe_exec
from arango_cypher.service.routes import cypher as cypher_routes
from arango_cypher.service.safe_exec import (
    PLAN_ESTIMATE_FIELDS,
    SCAN_COUNT_FIELDS,
    safe_explain_aql,
    withhold_plan_estimates,
    withhold_scan_counts,
)
from arango_cypher.tenant_plan_validator import TenantScopeViolation

client = TestClient(app)

_TENANT = "tenant-A"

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


def _plan() -> dict[str, Any]:
    """An EXPLAIN plan carrying every estimate field, nested as ArangoDB nests them."""
    return {
        "nodes": [
            {"type": "SingletonNode", "id": 1, "estimatedCost": 1, "estimatedNrItems": 1},
            {
                "type": "IndexNode",
                "id": 2,
                "estimatedCost": 12.5,
                "estimatedNrItems": 4000,
                "indexes": [{"type": "persistent", "fields": ["tenant_id"], "selectivityEstimate": 0.001}],
            },
            {
                "type": "SubqueryNode",
                "id": 3,
                "estimatedCost": 40,
                "estimatedNrItems": 4000,
                "subquery": {"nodes": [{"type": "EnumerateCollectionNode", "estimatedNrItems": 120}]},
            },
        ],
        "collections": [{"name": "Employee", "type": "read"}],
        "estimatedCost": 53.5,
        "estimatedNrItems": 4000,
        "rules": ["use-indexes"],
    }


def _estimate_fields(value: Any) -> set[str]:
    if isinstance(value, dict):
        found = {k for k in value if k in PLAN_ESTIMATE_FIELDS}
        for v in value.values():
            found |= _estimate_fields(v)
        return found
    if isinstance(value, list):
        return set().union(*(_estimate_fields(v) for v in value)) if value else set()
    return set()


def _db(plan: dict[str, Any] | None = None) -> MagicMock:
    db = MagicMock(spec=StandardDatabase)
    db.name = "testdb"
    db.aql = MagicMock(spec=AQL)
    db.aql.explain.return_value = plan if plan is not None else _plan()
    return db


def _session(db: MagicMock, *, tenant_id: str | None = None, is_admin: bool = False) -> _Session:
    return _Session(
        "test-token",
        db,
        MagicMock(spec=ArangoClient),
        tenant_id=tenant_id,
        tenant_key=tenant_id,
        is_admin=is_admin,
    )


class _RecordingValidator:
    """Stands in for ``tenant_plan_validator.validate_plan``, with its signature."""

    def __init__(self, refusal: TenantScopeViolation | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.refusal = refusal

    def __call__(
        self,
        *,
        db: Any,
        aql: str,
        bind_vars: dict[str, Any],
        manifest: Any,
        sharding_profile: dict[str, Any] | None,
        collection_to_entity: dict[str, str] | None = None,
        session: Any,
        plan_override: dict[str, Any] | None = None,
        admin_bypass: bool = False,
        bypass_reason: str = "",
    ) -> None:
        self.calls.append(
            {"aql": aql, "bind_vars": dict(bind_vars), "session": session, "manifest": manifest}
        )
        if self.refusal is not None:
            raise self.refusal


@pytest.fixture(autouse=True)
def _cleanup_overrides():
    yield
    app.dependency_overrides.pop(_get_session, None)


# ---------------------------------------------------------------------------
# withhold_plan_estimates
# ---------------------------------------------------------------------------


def test_withholding_drops_every_estimate_at_any_depth() -> None:
    plan = _plan()
    assert _estimate_fields(plan) == PLAN_ESTIMATE_FIELDS

    out = withhold_plan_estimates(plan)

    assert _estimate_fields(out) == set()
    assert out["collections"] == [{"name": "Employee", "type": "read"}]
    assert out["rules"] == ["use-indexes"]
    assert out["nodes"][1]["indexes"] == [{"type": "persistent", "fields": ["tenant_id"]}]
    assert out["nodes"][2]["subquery"] == {"nodes": [{"type": "EnumerateCollectionNode"}]}
    assert _estimate_fields(plan) == PLAN_ESTIMATE_FIELDS, "the input plan is left as it was"


@pytest.mark.parametrize("value", [None, "plan", 3, [], {}])
def test_withholding_passes_other_values_through(value: Any) -> None:
    assert withhold_plan_estimates(value) == value


# ---------------------------------------------------------------------------
# safe_explain_aql
# ---------------------------------------------------------------------------


def test_safe_explain_plans_and_never_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    validator = _RecordingValidator()
    monkeypatch.setattr(safe_exec, "validate_plan", validator)
    db = _db()
    session = _session(db, tenant_id=_TENANT)
    aql = "FOR e IN Employee FILTER e.tenant_id == @tenantId RETURN e"

    plan, bind_vars = safe_explain_aql(
        db=db, aql=aql, bind_vars={"tenantId": "tenant-B"}, session=session, mapping_dict=MAPPING
    )

    assert plan == _plan()
    assert bind_vars == {"tenantId": _TENANT}, "the session's tenant wins over the caller's"
    db.aql.explain.assert_called_once_with(aql, bind_vars={"tenantId": _TENANT})
    db.aql.execute.assert_not_called()
    assert len(validator.calls) == 1
    assert validator.calls[0]["bind_vars"] == {"tenantId": _TENANT}
    assert validator.calls[0]["session"] is session
    assert validator.calls[0]["manifest"] is not None


def test_safe_explain_refuses_what_layer_5_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = TenantScopeViolation(code="UNCONSTRAINED_COLLECTION_SCAN", message="unscoped scan of Employee")
    monkeypatch.setattr(safe_exec, "validate_plan", _RecordingValidator(refusal))
    db = _db()

    with pytest.raises(TenantScopeViolation) as exc_info:
        safe_explain_aql(
            db=db,
            aql="FOR e IN Employee RETURN e",
            bind_vars={},
            session=_session(db, tenant_id=_TENANT),
            mapping_dict=MAPPING,
        )

    assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"
    db.aql.explain.assert_not_called()
    db.aql.execute.assert_not_called()


def test_safe_explain_refuses_a_tenant_bound_session_without_a_mapping() -> None:
    db = _db()
    with pytest.raises(TenantScopeViolation) as exc_info:
        safe_explain_aql(
            db=db,
            aql="FOR e IN Employee RETURN e",
            bind_vars={},
            session=_session(db, tenant_id=_TENANT),
            mapping_dict=None,
        )
    assert exc_info.value.code == "NO_MAPPING_FOR_VALIDATION"
    db.aql.explain.assert_not_called()
    db.aql.execute.assert_not_called()


def test_safe_explain_plans_for_an_unbound_session_without_a_mapping() -> None:
    db = _db()
    plan, bind_vars = safe_explain_aql(
        db=db, aql="FOR e IN Employee RETURN e", bind_vars={"x": 1}, session=_session(db), mapping_dict=None
    )
    assert plan == _plan()
    assert bind_vars == {"x": 1}
    db.aql.execute.assert_not_called()


def test_the_plan_only_database_forwards_everything_else() -> None:
    db = _db()
    db.collection.return_value = "the Employee collection"
    plan_only = safe_exec._PlanOnlyDatabase(db)  # noqa: SLF001 - the adapter under test

    assert plan_only.name == "testdb"
    assert plan_only.collection("Employee") == "the Employee collection"
    assert plan_only.aql.explain("RETURN 1", bind_vars={}) == _plan()
    assert plan_only.aql.execute("RETURN 1", bind_vars={}, profile=True) == _plan()
    db.aql.execute.assert_not_called()


# ---------------------------------------------------------------------------
# POST /explain
# ---------------------------------------------------------------------------


def _explain(cypher: str = "MATCH (e:Employee) RETURN e.name") -> Any:
    return client.post("/explain", json={"cypher": cypher, "mapping": MAPPING})


def test_explain_for_an_unbound_session_is_unchanged() -> None:
    db = _db()
    app.dependency_overrides[_get_session] = lambda: _session(db)

    resp = _explain()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["plan"] == _plan(), "an unbound session keeps the estimates"
    assert body["tenantRewritesAql"] == []
    explained_aql = db.aql.explain.call_args.args[0]
    assert explained_aql == body["aql"]
    assert "@tenantId" not in body["aql"]


@pytest.mark.parametrize("is_admin", [False, True])
def test_explain_for_a_tenant_bound_session_shows_the_scoped_plan_without_estimates(
    monkeypatch: pytest.MonkeyPatch, is_admin: bool
) -> None:
    rewrites: list[dict[str, Any]] = []

    def fake_layer4(
        *,
        db: Any,
        aql: str,
        bind_vars: dict[str, Any] | None,
        session: Any,
        mapping_dict: dict[str, Any] | None,
    ) -> tuple[str, dict[str, Any], list[str]]:
        rewrites.append({"aql": aql, "session": session, "mapping_dict": mapping_dict})
        scoped = aql.replace("RETURN", "FILTER e.tenant_id == @tenantId RETURN", 1)
        return scoped, dict(bind_vars or {}), ["scoped Employee to the session tenant"]

    validator = _RecordingValidator()
    monkeypatch.setattr(cypher_routes, "apply_layer4_rewrite", fake_layer4)
    monkeypatch.setattr(safe_exec, "validate_plan", validator)
    db = _db()
    session = _session(db, tenant_id=_TENANT, is_admin=is_admin)
    app.dependency_overrides[_get_session] = lambda: session

    resp = _explain()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _estimate_fields(body["plan"]) == set()
    assert body["plan"]["collections"] == [{"name": "Employee", "type": "read"}]
    assert body["tenantRewritesAql"] == ["scoped Employee to the session tenant"]
    assert "@tenantId" in body["aql"]
    assert body["bind_vars"]["tenantId"] == _TENANT
    assert rewrites[0]["session"] is session and rewrites[0]["mapping_dict"] == MAPPING
    assert validator.calls[0]["aql"] == body["aql"]
    db.aql.explain.assert_called_once_with(body["aql"], bind_vars=body["bind_vars"])
    db.aql.execute.assert_not_called()


def test_explain_for_a_tenant_bound_session_is_refused_like_an_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_layer4(
        *,
        db: Any,
        aql: str,
        bind_vars: dict[str, Any] | None,
        session: Any,
        mapping_dict: dict[str, Any] | None,
    ) -> tuple[str, dict[str, Any], list[str]]:
        return aql, dict(bind_vars or {}), []

    refusal = TenantScopeViolation(code="UNCONSTRAINED_COLLECTION_SCAN", message="unscoped scan of Employee")
    monkeypatch.setattr(cypher_routes, "apply_layer4_rewrite", fake_layer4)
    monkeypatch.setattr(safe_exec, "validate_plan", _RecordingValidator(refusal))
    db = _db()
    app.dependency_overrides[_get_session] = lambda: _session(db, tenant_id=_TENANT)

    resp = _explain()

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "UNCONSTRAINED_COLLECTION_SCAN"
    db.aql.explain.assert_not_called()


# ---------------------------------------------------------------------------
# GET /schema/statistics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("is_admin", [False, True])
def test_statistics_refuse_a_tenant_bound_session(monkeypatch: pytest.MonkeyPatch, is_admin: bool) -> None:
    from arango_cypher import schema_acquire

    def must_not_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("statistics were computed for a tenant-bound session")

    monkeypatch.setattr(schema_acquire, "compute_statistics", must_not_run)
    monkeypatch.setattr(schema_acquire, "read_cached_mapping", must_not_run)
    db = _db()
    app.dependency_overrides[_get_session] = lambda: _session(db, tenant_id=_TENANT, is_admin=is_admin)

    resp = client.get("/schema/statistics")

    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    assert detail["error"] == "tenant_scope_violation"
    assert detail["code"] == "UNSCOPED_STATISTICS"
    assert detail["message"]


def test_statistics_serve_an_unbound_session(monkeypatch: pytest.MonkeyPatch) -> None:
    from arango_cypher import schema_acquire

    stats = {"collections": {"Employee": {"count": 4000}}}
    monkeypatch.setattr(schema_acquire, "read_cached_mapping", lambda db, **kwargs: _bundle())
    monkeypatch.setattr(schema_acquire, "compute_statistics", lambda db, bundle: stats)
    db = _db()
    app.dependency_overrides[_get_session] = lambda: _session(db)

    resp = client.get("/schema/statistics")

    assert resp.status_code == 200, resp.text
    assert resp.json()["statistics"] == stats


# ---------------------------------------------------------------------------
# GET /schema/introspect
# ---------------------------------------------------------------------------


def _bundle() -> MappingBundle:
    return MappingBundle(
        conceptual_schema=MAPPING["conceptualSchema"],
        physical_mapping={
            "entities": MAPPING["physicalMapping"]["entities"],
            "relationships": {
                "EMPLOYS": {**MAPPING["physicalMapping"]["relationships"]["EMPLOYS"], "edgeCount": 4000}
            },
        },
        metadata={
            "statistics": {
                "entities": {"Tenant": {"estimated_count": 2}, "Employee": {"estimated_count": 4000}},
                "relationships": {
                    "EMPLOYS": {
                        "edge_count": 4000,
                        "avg_out_degree": 2000.0,
                        "avg_in_degree": 1.0,
                        "cardinality_pattern": "1:N",
                        "selectivity": 0.5,
                    }
                },
            }
        },
        owl_turtle=None,
        source=MappingSource(kind="schema_analyzer_export"),
    )


@pytest.fixture
def _cached_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    from arango_cypher import schema_acquire
    from arango_cypher.service.routes import schema as schema_routes

    monkeypatch.setattr(schema_acquire, "read_cached_mapping", lambda db, **kwargs: _bundle())
    monkeypatch.setattr(schema_routes, "_maybe_recheck", lambda session, graph_name: False)


@pytest.mark.usefixtures("_cached_schema")
def test_introspect_withholds_counts_from_a_tenant_bound_session() -> None:
    db = _db()
    app.dependency_overrides[_get_session] = lambda: _session(db, tenant_id=_TENANT)

    resp = client.get("/schema/introspect")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ready"
    assert {e["label"] for e in body["entities"]} == {"Tenant", "Employee"}
    for ent in body["entities"]:
        assert "estimatedCount" not in ent
    (rel,) = body["relationships"]
    assert rel["type"] == "EMPLOYS" and rel["domain"] == "Tenant" and rel["range"] == "Employee"
    assert "edgeCount" not in rel
    assert "statistics" not in rel


@pytest.mark.usefixtures("_cached_schema")
def test_introspect_serves_counts_to_an_unbound_session() -> None:
    db = _db()
    app.dependency_overrides[_get_session] = lambda: _session(db)

    resp = client.get("/schema/introspect")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    counts = {e["label"]: e.get("estimatedCount") for e in body["entities"]}
    assert counts == {"Tenant": 2, "Employee": 4000}
    (rel,) = body["relationships"]
    assert rel["edgeCount"] == 4000
    assert rel["statistics"]["edgeCount"] == 4000


# ---------------------------------------------------------------------------
# POST /aql-profile
# ---------------------------------------------------------------------------


def _statistics() -> dict[str, Any]:
    """Execution statistics as python-arango's ``Cursor.statistics()`` names them."""
    return {
        "modified": 0,
        "ignored": 0,
        "scanned_full": 4001,
        "scanned_index": 0,
        "filtered": 4000,
        "full_count": 4001,
        "execution_time": 0.0002,
        "peak_memory_usage": 32768,
    }


def test_withholding_scan_counts_keeps_the_other_statistics() -> None:
    stats = _statistics()
    out = withhold_scan_counts(stats)
    assert set(out) == set(stats) - SCAN_COUNT_FIELDS
    assert out["execution_time"] == 0.0002 and out["modified"] == 0
    assert withhold_scan_counts(
        {"scannedFull": 1, "scannedIndex": 2, "fullCount": 3, "writesExecuted": 0}
    ) == {"writesExecuted": 0}


def _profiled_db() -> MagicMock:
    db = _db()
    cursor = MagicMock(spec=Cursor)
    cursor.__iter__.return_value = iter([{"name": "alice"}])
    cursor.statistics.return_value = _statistics()
    cursor.profile.return_value = {"executing": 0.0001}
    db.aql.execute.return_value = cursor
    return db


def _profile() -> Any:
    return client.post(
        "/aql-profile", json={"cypher": "MATCH (e:Employee) RETURN e.name", "mapping": MAPPING}
    )


@pytest.mark.parametrize("is_admin", [False, True])
def test_profile_for_a_tenant_bound_session_withholds_the_scan_counts(
    monkeypatch: pytest.MonkeyPatch, is_admin: bool
) -> None:
    def fake_layer4(
        *,
        db: Any,
        aql: str,
        bind_vars: dict[str, Any] | None,
        session: Any,
        mapping_dict: dict[str, Any] | None,
    ) -> tuple[str, dict[str, Any], list[str]]:
        scoped = aql.replace("RETURN", "FILTER e.tenant_id == @tenantId RETURN", 1)
        return scoped, dict(bind_vars or {}), ["scoped Employee to the session tenant"]

    monkeypatch.setattr(cypher_routes, "apply_layer4_rewrite", fake_layer4)
    monkeypatch.setattr(safe_exec, "validate_plan", _RecordingValidator())
    db = _profiled_db()
    app.dependency_overrides[_get_session] = lambda: _session(db, tenant_id=_TENANT, is_admin=is_admin)

    resp = _profile()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["results"] == [{"name": "alice"}]
    assert set(body["statistics"]) == set(_statistics()) - SCAN_COUNT_FIELDS
    assert body["profile"] == {"executing": 0.0001}


def test_profile_for_an_unbound_session_keeps_the_scan_counts() -> None:
    db = _profiled_db()
    app.dependency_overrides[_get_session] = lambda: _session(db)

    resp = _profile()

    assert resp.status_code == 200, resp.text
    assert resp.json()["statistics"] == _statistics()
