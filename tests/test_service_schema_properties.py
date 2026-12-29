"""``GET /schema/properties``: argument checks and the tenant-bound refusal.

The route samples a collection directly, with no mapping that Layer 4 or
Layer 5 could scope the read by, so a tenant-bound session is refused the way
``safe_execute_aql`` refuses an execute with no mapping
(docs/multitenant_prd.md §9.3).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from arango import ArangoClient
from arango.database import StandardDatabase
from fastapi.testclient import TestClient

from arango_cypher.service import _get_session, _Session, app
from arango_cypher.service.routes.schema import MAX_PROPERTY_SAMPLE

client = TestClient(app)

DOCS: list[dict[str, Any]] = [
    {"_key": "1", "_id": "Person/1", "name": "Ada", "age": 36},
    {"_key": "2", "_id": "Person/2", "name": "Alan", "age": 41},
]


def _install_session(*, tenant_id: str | None = None, is_admin: bool = False) -> MagicMock:
    """Install a session over a fake database whose AQL returns ``DOCS``."""
    db = MagicMock(spec=StandardDatabase)
    db.name = "testdb"
    db.aql = MagicMock()
    db.aql.execute.return_value = iter(DOCS)
    session = _Session(
        "test-token",
        db,
        MagicMock(spec=ArangoClient),
        tenant_id=tenant_id,
        tenant_key=tenant_id,
        is_admin=is_admin,
    )
    app.dependency_overrides[_get_session] = lambda: session
    return db


@pytest.fixture(autouse=True)
def _cleanup_overrides():
    yield
    app.dependency_overrides.pop(_get_session, None)


def test_unbound_session_gets_property_types():
    db = _install_session()
    resp = client.get("/schema/properties", params={"collection": "Person", "sample": 10})
    assert resp.status_code == 200
    body = resp.json()
    assert body["collection"] == "Person"
    assert body["sample_size"] == 10
    assert set(body["properties"]) == {"name", "age"}
    assert body["properties"]["age"]["type"] == "number"
    _, kwargs = db.aql.execute.call_args
    assert kwargs["bind_vars"] == {"@col": "Person", "n": 10}


def test_default_sample_is_100():
    db = _install_session()
    resp = client.get("/schema/properties", params={"collection": "Person"})
    assert resp.status_code == 200
    assert resp.json()["sample_size"] == 100
    _, kwargs = db.aql.execute.call_args
    assert kwargs["bind_vars"]["n"] == 100


@pytest.mark.parametrize("is_admin", [False, True])
def test_tenant_bound_session_is_refused_without_reading(is_admin: bool):
    db = _install_session(tenant_id="acme", is_admin=is_admin)
    resp = client.get("/schema/properties", params={"collection": "Person"})
    assert resp.status_code == 403
    detail = resp.json()["detail"]
    assert detail["error"] == "tenant_scope_violation"
    assert detail["code"] == "NO_MAPPING_FOR_VALIDATION"
    assert detail["message"]
    db.aql.execute.assert_not_called()


@pytest.mark.parametrize("sample", [0, -1, MAX_PROPERTY_SAMPLE + 1, 10_000_000])
def test_sample_out_of_range_is_rejected(sample: int):
    db = _install_session()
    resp = client.get("/schema/properties", params={"collection": "Person", "sample": sample})
    assert resp.status_code == 422
    db.aql.execute.assert_not_called()


def test_largest_sample_is_accepted():
    db = _install_session()
    resp = client.get("/schema/properties", params={"collection": "Person", "sample": MAX_PROPERTY_SAMPLE})
    assert resp.status_code == 200
    _, kwargs = db.aql.execute.call_args
    assert kwargs["bind_vars"]["n"] == MAX_PROPERTY_SAMPLE


@pytest.mark.parametrize("collection", ["", "1abc", "a b", "Person/1", "x" * 257, "Pérson"])
def test_invalid_collection_name_is_rejected(collection: str):
    db = _install_session()
    resp = client.get("/schema/properties", params={"collection": collection})
    assert resp.status_code == 400
    db.aql.execute.assert_not_called()


def test_requires_session():
    resp = client.get("/schema/properties", params={"collection": "Person"})
    assert resp.status_code == 401
