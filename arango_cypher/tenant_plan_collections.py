"""Which collections a plan node reads, and how each is tenant-scoped.

Shared by Layer 4 (:mod:`arango_cypher.tenant_ast_aql`) and Layer 5
(:mod:`arango_cypher.tenant_plan_validator`) so both decide from the same
facts whether a collection, or a traversal, needs the tenant guard and on
which field. Inputs are the tenant-scope manifest, the sharding profile
(``metadata.shardingProfile``) and the collection-to-entity map; nothing
here reads the AQL or the plan's expressions.
"""

from __future__ import annotations

from typing import Any

from .nl2cypher.tenant_scope import EntityTenantRole, TenantScopeManifest

__all__ = [
    "collection_layout_kind",
    "collection_role",
    "collection_tenant_field",
    "collection_touches_tenant",
    "tenant_root_collections",
    "traversal_graph_name",
    "traversal_reachable_vertex_collections",
    "traversal_tenant_fields",
    "traversal_vertex_collections",
]


def collection_layout_kind(collection: str, sharding_profile: dict[str, Any] | None) -> str:
    """``satellite`` / ``smartgraph`` / ``regular`` / ``system`` /
    ``tenant-root`` / ``unknown`` for *collection*, from the profile's
    ``members``."""
    members = (sharding_profile or {}).get("members") or {}
    if isinstance(members, dict):
        member = members.get(collection)
        if isinstance(member, dict):
            kind = member.get("kind")
            if isinstance(kind, str) and kind:
                return kind.lower()
    return "unknown"


def _entity_of(
    collection: str, manifest: TenantScopeManifest, collection_to_entity: dict[str, str]
) -> str | None:
    return collection_to_entity.get(collection) or (collection if collection in manifest.entities else None)


def collection_role(
    collection: str, manifest: TenantScopeManifest, collection_to_entity: dict[str, str]
) -> EntityTenantRole | None:
    """The tenant role of *collection*'s entity, or ``None`` when unmapped."""
    entity = _entity_of(collection, manifest, collection_to_entity)
    return manifest.role_of(entity) if entity is not None else None


def _smartgraph_attribute(collection: str, sharding_profile: dict[str, Any] | None) -> str | None:
    graphs = (sharding_profile or {}).get("graphs") or []
    if not isinstance(graphs, list):
        return None
    for g in graphs:
        if not isinstance(g, dict):
            continue
        verts = g.get("vertexCollections") or g.get("vertex_collections") or []
        edges = g.get("edgeCollections") or g.get("edge_collections") or []
        if collection in (verts or []) or collection in (edges or []):
            attr = g.get("smartGraphAttribute") or g.get("smart_graph_attribute")
            if isinstance(attr, str) and attr:
                return attr
    return None


def collection_tenant_field(
    collection: str,
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str],
) -> str | None:
    """The entity's denormalised tenant column, or the graph-level
    ``smartGraphAttribute`` when no denorm field is declared but the
    collection is sharded by the attribute."""
    entity = _entity_of(collection, manifest, collection_to_entity)
    if entity is not None:
        scope = manifest.entities.get(entity)
        if scope is not None and scope.denorm_field:
            return scope.denorm_field
    return _smartgraph_attribute(collection, sharding_profile)


def collection_touches_tenant(
    collection: str,
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str],
) -> bool:
    """Whether reading *collection* requires a tenant predicate.

    True iff the collection's physical layout is not satellite/system and
    the manifest classifies it as ``TENANT_SCOPED`` or ``TENANT_ROOT``, or
    its layout is ``smartgraph`` / ``regular`` whatever its role
    (fail closed on a collection the manifest does not place).
    """
    kind = collection_layout_kind(collection, sharding_profile)
    if kind in {"satellite", "system"}:
        return False
    role = collection_role(collection, manifest, collection_to_entity)
    if role in {EntityTenantRole.TENANT_SCOPED, EntityTenantRole.TENANT_ROOT}:
        return True
    return kind in {"smartgraph", "regular"}


def tenant_root_collections(
    collections: list[str],
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str],
) -> list[str]:
    """The tenant-root collections among *collections*: those whose entity
    is ``TENANT_ROOT`` and whose layout is not satellite or system.

    A collection several entities share takes the most guarded one's role
    (``safe_exec._collection_to_entity_map``), so one that also holds
    tenant-scoped rows is not a root here: a document in it keyed like the
    tenant could be another entity's.
    """
    return [
        c
        for c in dict.fromkeys(collections)
        if collection_layout_kind(c, sharding_profile) not in {"satellite", "system"}
        and collection_role(c, manifest, collection_to_entity) is EntityTenantRole.TENANT_ROOT
    ]


def traversal_reachable_vertex_collections(
    node: dict[str, Any],
    sharding_profile: dict[str, Any] | None,
    manifest: TenantScopeManifest,
    collection_to_entity: dict[str, str],
) -> list[str]:
    """The vertex collections a TraversalNode may reach.

    A named graph's are its vertex collections
    (:func:`traversal_vertex_collections`). A traversal over edge
    collections goes wherever its edges point, which the plan does not
    say: its ``vertexCollections`` lists only the collections the query
    itself names, so a traversal from a fixed vertex id, or from a
    collection of global data, lists none that are tenant-scoped. Such a
    traversal may therefore reach every collection the schema knows: the
    plan's, the sharding profile's members and graph vertex collections,
    the mapping's, and the manifest's entities. Edge collections are left
    out.
    """
    known = traversal_vertex_collections(node, sharding_profile)
    if traversal_graph_name(node):
        return known
    profile = sharding_profile or {}
    graphs = [g for g in profile.get("graphs") or [] if isinstance(g, dict)]
    raw_edges = node.get("edgeCollections")
    edges = {c for c in raw_edges if isinstance(c, str)} if isinstance(raw_edges, list) else set()
    for g in graphs:
        edges.update(
            c for c in (g.get("edgeCollections") or g.get("edge_collections") or []) if isinstance(c, str)
        )
    out = [*known, *schema_collections(manifest, sharding_profile, collection_to_entity)]
    return [c for c in dict.fromkeys(out) if c not in edges]


def schema_collections(
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str],
) -> list[str]:
    """Every vertex collection the schema knows, without duplicates: the
    sharding profile's members and graph vertex collections, the mapping's
    collections, and the manifest's entities no collection is mapped to.
    """
    profile = sharding_profile or {}
    out: list[str] = []
    members = profile.get("members")
    if isinstance(members, dict):
        out.extend(c for c in members if isinstance(c, str))
    for g in profile.get("graphs") or []:
        if isinstance(g, dict):
            out.extend(
                c
                for c in (g.get("vertexCollections") or g.get("vertex_collections") or [])
                if isinstance(c, str)
            )
    out.extend(collection_to_entity)
    mapped = set(collection_to_entity.values())
    out.extend(entity for entity in manifest.entities if entity not in mapped)
    return list(dict.fromkeys(out))


def schema_touches_tenant(
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str],
) -> bool:
    """Whether any collection the schema knows holds tenant data
    (:func:`collection_touches_tenant`). A schema with none has nothing
    to isolate."""
    return any(
        collection_touches_tenant(c, manifest, sharding_profile, collection_to_entity)
        for c in schema_collections(manifest, sharding_profile, collection_to_entity)
    )


def traversal_tenant_fields(
    vertex_collections: list[str],
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str],
) -> set[str]:
    """The tenant fields of the tenant-scoped collections among
    *vertex_collections* (a traversal is guarded on one of them; several
    means it cannot be)."""
    return {
        field_name
        for c in vertex_collections
        if collection_touches_tenant(c, manifest, sharding_profile, collection_to_entity)
        and (field_name := collection_tenant_field(c, manifest, sharding_profile, collection_to_entity))
    }


def traversal_graph_name(node: dict[str, Any]) -> str | None:
    """The named graph a TraversalNode walks: ``graph`` is its name in a real
    plan (a list of edge collections for an anonymous traversal)."""
    for key in ("graphName", "graph"):
        name = node.get(key)
        if isinstance(name, str) and name:
            return name
    return None


def traversal_vertex_collections(node: dict[str, Any], sharding_profile: dict[str, Any] | None) -> list[str]:
    """The vertex collections a TraversalNode may reach.

    A real plan lists them at the node's top level (``vertexCollections``,
    which for an anonymous traversal also names its edge collections; those
    are dropped). Otherwise they come from ``graph.vertexCollections``, from
    the named graph in *sharding_profile*, or from the profile's graphs that
    hold the traversal's edge collections.
    """
    raw_edges = node.get("edgeCollections")
    edges = {c for c in raw_edges if isinstance(c, str)} if isinstance(raw_edges, list) else set()
    top = node.get("vertexCollections")
    if isinstance(top, list) and top:
        return [c for c in top if isinstance(c, str) and c not in edges]
    graph = node.get("graph")
    if isinstance(graph, dict):
        verts = graph.get("vertexCollections") or graph.get("vertex_collections")
        if isinstance(verts, list):
            return [v for v in verts if isinstance(v, str)]
    graph_name = traversal_graph_name(node)
    out: list[str] = []
    for g in (sharding_profile or {}).get("graphs") or []:
        if not isinstance(g, dict):
            continue
        g_edges = g.get("edgeCollections") or g.get("edge_collections") or []
        if (graph_name and g.get("name") == graph_name) or (not graph_name and edges & set(g_edges)):
            verts = g.get("vertexCollections") or g.get("vertex_collections") or []
            out.extend(v for v in verts if isinstance(v, str))
    return list(dict.fromkeys(out))
