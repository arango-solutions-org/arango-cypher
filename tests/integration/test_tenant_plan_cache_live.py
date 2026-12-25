"""Layer 5's plan-shape cache on ArangoDB: a certification holds only for
the bind values it was made with.

A bind can name the collection a plan scans (``@@c``) or the attribute a
FILTER tests (``d.@f``), so the same query text has different plans for
different values. The unit counterparts are in
``tests/test_tenant_plan_cache.py`` and ``tests/test_redteam_tenant_corpus.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.tenant_plan_validator import (
    TenantScopeViolation,
    plan_cache_stats,
    reset_plan_cache,
    validate_plan,
)
from tests.test_tenant_plan_validator import _FakeSession, _manifest, _sharding_profile

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_plan_cache_it"
_A = "tenant-A-uuid"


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
        database.create_collection("Country").insert({"_key": "fr"})
        database.create_collection("Asset").import_bulk(
            [{"_key": "a1", "TENANT_HEX_ID": _A}, {"_key": "b1", "TENANT_HEX_ID": "tenant-B-uuid"}]
        )
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


@pytest.fixture(autouse=True)
def _empty_cache() -> Iterator[None]:
    reset_plan_cache()
    yield
    reset_plan_cache()


def _validate(db: Any, aql: str, bind_vars: dict[str, Any], session: Any = None) -> None:
    validate_plan(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        session=session or _FakeSession(),
    )


def test_a_collection_bind_does_not_reuse_another_collections_certification(db: Any) -> None:
    aql = "FOR d IN @@c RETURN d._key"
    _validate(db, aql, {"@c": "Country"})
    with pytest.raises(TenantScopeViolation):
        _validate(db, aql, {"@c": "Asset"})


def test_an_attribute_bind_does_not_reuse_another_attributes_certification(db: Any) -> None:
    aql = "FOR d IN Asset FILTER d.@f == @tenantId RETURN d._key"
    _validate(db, aql, {"f": "TENANT_HEX_ID", "tenantId": _A})
    with pytest.raises(TenantScopeViolation):
        _validate(db, aql, {"f": "_key", "tenantId": _A})


def test_a_certification_is_reused_for_the_same_binds_and_another_tenant(db: Any) -> None:
    aql = "FOR d IN Asset FILTER d.TENANT_HEX_ID == @tenantId RETURN d._key"
    _validate(db, aql, {"tenantId": _A})
    b = "tenant-B-uuid"
    _validate(db, aql, {"tenantId": b}, session=_FakeSession(token="session-B", tenant_id=b, tenant_key=b))
    stats = plan_cache_stats()
    assert (stats["misses"], stats["hits"]) == (1, 1)
