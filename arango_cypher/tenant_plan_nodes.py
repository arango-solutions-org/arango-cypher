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
