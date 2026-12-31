"""Layer 5 refuses the service's own collections in a schema with tenant data.

The schema caches and the mined-examples collection
(:func:`arango_cypher.service_collections.service_collections`) carry no
tenant field, so the walk alone would pass them as non-tenant data.
``tenant_plan_nodes.find_service_collection`` names the first one a plan uses
and ``validate_plan`` refuses it with ``SERVICE_COLLECTION_ACCESS``.
``tests/integration/test_tenant_service_collections_live.py`` checks the
same against a real EXPLAIN.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_cypher.query_mining.store import COLLECTION_ENV
from arango_cypher.schema_cache import DEFAULT_CACHE_COLLECTION
from arango_cypher.tenant_plan_nodes import find_service_collection
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import (
    _call_validate,
    _FakeSession,
    _global_only_manifest,
    _manifest,
    _return_node,
    _sharding_profile,
    _singleton_node,
)

SERVICE = [
    DEFAULT_CACHE_COLLECTION,
    "arango_sparql_schema_cache",
    "arango_cypher_examples",
    "arango_sparql_examples",
]


def _scan(collection: str, nid: int = 2) -> dict[str, Any]:
    return {
        "type": "EnumerateCollectionNode",
        "id": nid,
        "collection": collection,
        "outVariable": {"name": "d", "id": 100 + nid},
    }


def _plan(nodes: list[dict[str, Any]], collections: list[str] | None = None) -> dict[str, Any]:
    plan: dict[str, Any] = {"nodes": nodes}
    if collections is not None:
        plan["collections"] = [{"name": c, "type": "read"} for c in collections]
    return plan


def _find(plan: dict[str, Any]) -> str | None:
    found = find_service_collection(plan, plan["nodes"])
    return found.collection if found is not None else None


class TestFindServiceCollection:
    @pytest.mark.parametrize("collection", SERVICE)
    def test_a_scan_of_a_service_collection_is_named(self, collection: str) -> None:
        assert _find(_plan([_singleton_node(), _scan(collection)])) == collection

    def test_the_plan_collections_list_is_read(self) -> None:
        plan = _plan([_singleton_node(), _return_node(nid=2)], collections=[DEFAULT_CACHE_COLLECTION])
        assert _find(plan) == DEFAULT_CACHE_COLLECTION

    def test_a_subquery_body_is_searched(self) -> None:
        sub = {
            "type": "SubqueryNode",
            "id": 2,
            "subquery": {"nodes": [_singleton_node(), _scan(SERVICE[2], 3)]},
        }
        assert _find(_plan([_singleton_node(), sub])) == SERVICE[2]

    def test_a_join_lookup_is_searched(self) -> None:
        join = {
            "type": "JoinNode",
            "id": 2,
            "indexInfos": [{"collection": "Employee"}, {"collection": SERVICE[0]}],
        }
        assert _find(_plan([_singleton_node(), join])) == SERVICE[0]

    def test_a_traversal_collection_is_searched(self) -> None:
        trav = {
            "type": "TraversalNode",
            "id": 2,
            "edgeCollections": ["reportsTo"],
            "vertexCollections": [SERVICE[1]],
        }
        assert _find(_plan([_singleton_node(), trav])) == SERVICE[1]

    def test_the_configured_examples_collection_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(COLLECTION_ENV, "my_examples")
        assert _find(_plan([_singleton_node(), _scan("my_examples")])) == "my_examples"

    def test_ordinary_collections_are_not_named(self) -> None:
        plan = _plan(
            [_singleton_node(), _scan("Employee"), _scan("Country", 3)],
            collections=["Employee", "Country", "arango_cypher_schema_cache_old"],
        )
        assert _find(plan) is None

    def test_malformed_entries_are_ignored(self) -> None:
        plan = {"nodes": ["x", {"collection": 7}, {"indexInfos": ["y"]}], "collections": ["z", {"name": 3}]}
        assert find_service_collection(plan, plan["nodes"]) is None


class TestValidatePlanRefusesServiceCollections:
    @pytest.mark.parametrize("collection", SERVICE)
    def test_a_tenant_bound_session_is_refused(self, collection: str) -> None:
        plan = _plan([_singleton_node(), _scan(collection), _return_node(nid=3)], collections=[collection])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "SERVICE_COLLECTION_ACCESS"
        assert collection in str(exc_info.value)

    def test_an_unbound_session_is_refused_too(self) -> None:
        plan = _plan([_singleton_node(), _scan(SERVICE[0]), _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={}, session=_FakeSession(tenant_id=None, tenant_key=None))
        assert exc_info.value.code == "SERVICE_COLLECTION_ACCESS"

    def test_a_global_collection_is_still_accepted(self) -> None:
        _call_validate(plan=_plan([_singleton_node(), _scan("Country"), _return_node(nid=3)]))

    def test_a_schema_without_tenant_data_allows_it(self) -> None:
        _call_validate(
            plan=_plan([_singleton_node(), _scan(SERVICE[0]), _return_node(nid=3)]),
            bind_vars={},
            manifest=_global_only_manifest(),
            sharding_profile={},
            collection_to_entity={"Node": "ORG"},
            session=_FakeSession(tenant_id=None, tenant_key=None),
        )

    def test_an_admin_bypass_allows_it(self) -> None:
        validate_plan(
            db=None,
            aql="hand-crafted",
            bind_vars={"tenantId": "tenant-A-uuid"},
            manifest=_manifest(),
            sharding_profile=_sharding_profile(),
            session=_FakeSession(is_admin=True),
            plan_override=_plan([_singleton_node(), _scan(SERVICE[0]), _return_node(nid=3)]),
            admin_bypass=True,
            bypass_reason="audit",
        )
