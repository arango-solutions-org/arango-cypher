"""Which EXPLAIN plan nodes Layer 5 can vouch for.

Layer 5 checks collection scans, index lookups, traversals and (on 3.12) the
index lookups a ``JoinNode`` merges; it walks subquery bodies. Every other
node it lets through must neither read a collection nor change one: the
nodes in :data:`PASS_THROUGH_NODE_TYPES` only compute, filter, sort, group,
limit or move rows the checked nodes produced.

Anything else is refused in a schema with tenant data
(:func:`find_unchecked_node`), the unknown included, so a node type a later
ArangoDB adds is refused until it is reviewed. That covers the writes
(``UpdateNode``, ``RemoveNode``, ``InsertNode``, ``ReplaceNode``,
``UpsertNode`` and their cluster forms), which can name their document by
key with no scan in the plan, the path searches (``ShortestPathNode``,
``EnumeratePathsNode``), views (``EnumerateViewNode``) and vector search,
none of which Layer 5 checks against the tenant.

The service's own collections (:func:`arango_cypher.service_collections.service_collections`:
the schema caches and the mined examples) are refused too
(:func:`find_service_collection`). They hold no tenant field, so the walk
would let them through as non-tenant data, but they are built from every
tenant's documents and queries.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Nodes Layer 5 checks itself (tenant_plan_validator._PlanWalker._check_node).
CHECKED_NODE_TYPES = frozenset(
    {"EnumerateCollectionNode", "IndexNode", "TraversalNode", "JoinNode", "SubqueryNode"}
)

# Nodes that read and change no collection: they work on rows the checked
# nodes produced. MaterializeNode fetches the documents of an IndexNode's
# rows (late materialization); the cluster nodes move rows between servers.
PASS_THROUGH_NODE_TYPES = frozenset(
    {
        "SingletonNode",
        "CalculationNode",
        "FilterNode",
        "ReturnNode",
        "LimitNode",
        "SortNode",
        "CollectNode",
        "WindowNode",
        "EnumerateListNode",
        "NoResultsNode",
        "SubqueryStartNode",
        "SubqueryEndNode",
        "MaterializeNode",
        "RemoteNode",
        "ScatterNode",
        "DistributeNode",
        "GatherNode",
        "DistributeConsumerNode",
        "AsyncNode",
        "MutexNode",
        "ParallelStartNode",
        "ParallelEndNode",
    }
)


@dataclass(frozen=True)
class UncheckedNode:
    """A plan node Layer 5 cannot vouch for."""

    node_type: str
    code: str = "UNCHECKED_PLAN_NODE"

    @property
    def message(self) -> str:
        return (
            f"plan has a {self.node_type!r} node, which Layer 5 does not check against the "
            "session tenant (writes, path searches, views and vector search are refused in a "
            "schema with tenant data)"
        )


def join_members(node: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The index lookups a 3.12 ``JoinNode`` merges, each shaped as the
    ``IndexNode`` it replaces, or ``None`` when its ``indexInfos`` cannot be
    read (then the node is refused as unchecked)."""
    infos = node.get("indexInfos")
    if not isinstance(infos, list) or not infos:
        return None
    members: list[dict[str, Any]] = []
    for info in infos:
        if not isinstance(info, dict) or not isinstance(info.get("collection"), str):
            return None
        out = info.get("outVariable")
        if not isinstance(out, dict) or not isinstance(out.get("name"), str):
            return None
        member: dict[str, Any] = {
            "type": "IndexNode",
            "id": node.get("id"),
            "collection": info["collection"],
            "outVariable": out,
            "condition": info.get("condition"),
        }
        if isinstance(info.get("filter"), dict):
            member["filter"] = info["filter"]
        members.append(member)
    return members


def find_unchecked_node(nodes: list[Any]) -> UncheckedNode | None:
    """The first node in *nodes* (subquery bodies included) that Layer 5
    neither checks nor may pass, or ``None``."""
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_type = node.get("type")
        if not isinstance(node_type, str):
            return UncheckedNode(node_type=repr(node_type))
        if node_type == "JoinNode" and join_members(node) is None:
            return UncheckedNode(node_type=node_type)
        if node_type == "SubqueryNode":
            sub = node.get("subquery")
            sub_nodes = sub.get("nodes") if isinstance(sub, dict) else None
            found = find_unchecked_node(sub_nodes) if isinstance(sub_nodes, list) else None
            if found is not None:
                return found
            continue
        if node_type not in CHECKED_NODE_TYPES and node_type not in PASS_THROUGH_NODE_TYPES:
            return UncheckedNode(node_type=node_type)
    return None


@dataclass(frozen=True)
class ServiceCollectionAccess:
    """A plan that uses one of the service's own collections."""

    collection: str
    code: str = "SERVICE_COLLECTION_ACCESS"

    @property
    def message(self) -> str:
        return (
            f"plan uses {self.collection!r}, a collection this service keeps for itself "
            "(schema cache or mined examples); it is refused in a schema with tenant data"
        )


def _node_collections(nodes: list[Any]) -> list[str]:
    """The collections *nodes* name (subquery bodies included): each node's
    ``collection``, a ``JoinNode``'s ``indexInfos`` and a traversal's edge
    and vertex collections."""
    names: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        coll = node.get("collection")
        if isinstance(coll, str):
            names.append(coll)
        for info in node.get("indexInfos") or []:
            if isinstance(info, dict) and isinstance(info.get("collection"), str):
                names.append(info["collection"])
        for key in ("edgeCollections", "vertexCollections"):
            listed = node.get(key)
            if isinstance(listed, list):
                names.extend(c for c in listed if isinstance(c, str))
        sub = node.get("subquery")
        sub_nodes = sub.get("nodes") if isinstance(sub, dict) else None
        if isinstance(sub_nodes, list):
            names.extend(_node_collections(sub_nodes))
    return names


def find_service_collection(plan: dict[str, Any], nodes: list[Any]) -> ServiceCollectionAccess | None:
    """The first of the service's own collections the plan uses, or ``None``.

    Reads the plan's ``collections`` list (every collection the query uses,
    as ArangoDB's EXPLAIN reports it) and the collections the nodes name.
    """
    # Imported here: service_collections reaches the query-mining store, which
    # imports the translator.
    from .service_collections import service_collections

    names: list[str] = []
    listed = plan.get("collections")
    if isinstance(listed, list):
        names.extend(c["name"] for c in listed if isinstance(c, dict) and isinstance(c.get("name"), str))
    names.extend(_node_collections(nodes))
    reserved = service_collections()
    for name in names:
        if name in reserved:
            return ServiceCollectionAccess(collection=name)
    return None
