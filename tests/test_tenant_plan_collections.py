"""Tests for :mod:`arango_cypher.tenant_plan_collections`, the collection
facts Layer 4 and Layer 5 share."""

from __future__ import annotations

from typing import Any

from arango_cypher.nl2cypher.tenant_scope import EntityScope, EntityTenantRole, TenantScopeManifest
from arango_cypher.tenant_plan_collections import (
    collection_tenant_field,
    collection_touches_tenant,
    schema_touches_tenant,
    traversal_reachable_vertex_collections,
    traversal_tenant_fields,
)

_MANIFEST = TenantScopeManifest(
    tenant_entity="Tenant",
    entities={
        "Tenant": EntityScope(role=EntityTenantRole.TENANT_ROOT),
        "Employee": EntityScope(role=EntityTenantRole.TENANT_SCOPED, denorm_field="TENANT_HEX_ID"),
        "Asset": EntityScope(role=EntityTenantRole.TENANT_SCOPED),
        "Country": EntityScope(role=EntityTenantRole.GLOBAL),
    },
)
_PROFILE: dict[str, Any] = {
    "members": {
        "Tenant": {"kind": "tenant-root"},
        "Employee": {"kind": "smartgraph"},
        "Asset": {"kind": "smartgraph"},
        "Country": {"kind": "satellite"},
    },
    "graphs": [
        {
            "name": "TenantGraph",
            "smartGraphAttribute": "TENANT_HEX_ID",
            "vertexCollections": ["Tenant", "Employee", "Asset"],
            "edgeCollections": ["TENANTOWNSASSET"],
        },
        {"name": "CountryGraph", "vertexCollections": ["Country"], "edgeCollections": ["IN_COUNTRY"]},
    ],
}


def _node(**fields: Any) -> dict[str, Any]:
    return {"type": "TraversalNode", **fields}


class TestReachableVertexCollections:
    def test_a_named_graph_reaches_its_own_vertex_collections(self) -> None:
        node = _node(graph="CountryGraph", vertexCollections=["Country"])
        assert traversal_reachable_vertex_collections(node, _PROFILE, _MANIFEST, {}) == ["Country"]

    def test_a_traversal_over_edges_may_reach_every_known_collection(self) -> None:
        # The plan of ``FOR v IN OUTBOUND 'Asset/b1' LINK`` lists only LINK.
        node = _node(graph=["LINK"], vertexCollections=["LINK"], edgeCollections=["LINK"])
        reached = traversal_reachable_vertex_collections(node, _PROFILE, _MANIFEST, {})
        assert set(reached) == {"Tenant", "Employee", "Asset", "Country"}

    def test_edge_collections_are_left_out(self) -> None:
        node = _node(graph=["LINK"], vertexCollections=["Country", "LINK"], edgeCollections=["LINK"])
        reached = traversal_reachable_vertex_collections(node, _PROFILE, _MANIFEST, {})
        assert "LINK" not in reached
        assert not {"TENANTOWNSASSET", "IN_COUNTRY"} & set(reached)

    def test_a_mapped_collection_counts_under_its_own_name(self) -> None:
        # Without a sharding profile, the mapping and the manifest are what
        # is known; a mapped entity's name is not added again as a collection.
        node = _node(graph=["LINK"], vertexCollections=["LINK"], edgeCollections=["LINK"])
        reached = traversal_reachable_vertex_collections(node, None, _MANIFEST, {"emp_v": "Employee"})
        assert set(reached) == {"emp_v", "Tenant", "Asset", "Country"}


class TestTenantFields:
    def test_satellite_and_global_collections_add_no_field(self) -> None:
        assert not collection_touches_tenant("Country", _MANIFEST, _PROFILE, {})
        assert traversal_tenant_fields(["Country"], _MANIFEST, _PROFILE, {}) == set()

    def test_denorm_field_then_smartgraph_attribute(self) -> None:
        assert collection_tenant_field("Employee", _MANIFEST, _PROFILE, {}) == "TENANT_HEX_ID"
        assert collection_tenant_field("Asset", _MANIFEST, _PROFILE, {}) == "TENANT_HEX_ID"

    def test_a_tenant_collection_without_a_field_adds_none(self) -> None:
        profile = {"members": {"Loose": {"kind": "regular"}}}
        assert collection_touches_tenant("Loose", _MANIFEST, profile, {})
        assert traversal_tenant_fields(["Loose", "Employee"], _MANIFEST, profile, {}) == {"TENANT_HEX_ID"}

    def test_several_fields_are_all_returned(self) -> None:
        manifest = TenantScopeManifest(
            tenant_entity=None,
            entities={
                "A": EntityScope(role=EntityTenantRole.TENANT_SCOPED, denorm_field="t1"),
                "B": EntityScope(role=EntityTenantRole.TENANT_SCOPED, denorm_field="t2"),
            },
        )
        assert traversal_tenant_fields(["A", "B"], manifest, {}, {}) == {"t1", "t2"}


class TestSchemaTouchesTenant:
    def test_a_schema_with_tenant_data(self) -> None:
        assert schema_touches_tenant(_MANIFEST, _PROFILE, {})

    def test_a_schema_with_only_global_data(self) -> None:
        manifest = TenantScopeManifest(
            tenant_entity=None,
            entities={"Country": EntityScope(role=EntityTenantRole.GLOBAL)},
        )
        assert not schema_touches_tenant(manifest, {}, {"countries": "Country"})

    def test_a_smartgraph_member_counts_without_a_manifest_entry(self) -> None:
        manifest = TenantScopeManifest(tenant_entity=None, entities={})
        profile = {"members": {"Orders": {"kind": "smartgraph"}}}
        assert schema_touches_tenant(manifest, profile, {})
