"""Read a 3.12 plan's loaded attributes as the attributes they are.

ArangoDB 3.12 loads the attributes a query reads into variables of their own:
a scan of ``Asset`` as ``s`` carries ``projections: [{"path":
["TENANT_HEX_ID"], "variable": {"id": 4, "name": "4"}}]``, and a FILTER the
optimizer does not fuse into the scan then compares variable ``4``, not
``s.TENANT_HEX_ID``. A document fetched late does the same one step on: a
``MaterializeNode`` gives ``s`` (its ``oldDocVariable``) a new variable, and
may project from that one. Layers 4 and 5 look for ``s.<tenant field>``, so
they took a tenant's own FILTER for missing: Layer 4 added it again and Layer
5 refused the query.

:func:`resolve_loaded_attributes` puts the attribute access back, so both
layers read one spelling on every version (3.11 lists projections as plain
paths and keeps ``s.TENANT_HEX_ID``). It changes how an operand is written,
never what is compared, and matches variables by ``id``, which is unique in a
plan. A variable it cannot place stays as it is, and then scopes nothing: an
unknown shape is refused, not trusted.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

# Nodes that bind a document variable and may load its attributes. A
# JoinNode does so in each entry of its ``indexInfos``.
_LOADING_NODE_TYPES = frozenset({"EnumerateCollectionNode", "IndexNode", "JoinNode", "MaterializeNode"})


def resolve_loaded_attributes(plan: dict[str, Any]) -> dict[str, Any]:
    """*plan* with every reference to a loaded attribute written as the
    attribute access it stands for. *plan* itself is not changed, and is
    returned as is when it loads none."""
    meanings = _meanings(plan)
    return _rewrite(plan, meanings) if meanings else plan


def _all_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    nodes = plan.get("nodes")
    for node in nodes if isinstance(nodes, list) else []:
        if isinstance(node, dict):
            yield node
            if isinstance(node.get("subquery"), dict):
                yield from _all_nodes(node["subquery"])


def _variable(value: Any) -> dict[str, Any] | None:
    """*value* as an EXPLAIN variable with a usable id and name, or None."""
    if not isinstance(value, dict) or not isinstance(value.get("name"), str):
        return None
    return value if type(value.get("id")) is int else None


def _meanings(plan: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """What each loaded variable stands for, by id: an ``attribute access``
    on, or a ``reference`` to, the variable the query itself named.

    An id that two places define is left out: it has no single meaning.
    """
    found: dict[int, dict[str, Any]] = {}
    defined: set[int] = set()
    ambiguous: set[int] = set()

    def define(var_id: int, meaning: dict[str, Any] | None) -> None:
        if var_id in defined:
            ambiguous.add(var_id)
        defined.add(var_id)
        if meaning is not None:
            found[var_id] = meaning

    for node in _all_nodes(plan):
        loads = node.get("type") in _LOADING_NODE_TYPES
        infos = node.get("indexInfos")
        members = infos if node.get("type") == "JoinNode" and isinstance(infos, list) else [node]
        for member in members:
            if not isinstance(member, dict):
                continue
            out = _variable(member.get("outVariable"))
            if out is None:
                continue
            old = _variable(node.get("oldDocVariable")) if node.get("type") == "MaterializeNode" else None
            define(out["id"], _reference(old) if old is not None and old["id"] != out["id"] else None)
            projections = member.get("projections") if loads else None
            for projection in projections if isinstance(projections, list) else []:
                loaded = _variable(projection.get("variable")) if isinstance(projection, dict) else None
                if loaded is None:
                    continue
                define(loaded["id"], _attribute(out, projection.get("path")))

    for var_id in ambiguous:
        found.pop(var_id, None)
    # A projection from a materialized document reads that document's own
    # variable first: follow it back to the one the query named.
    return {var_id: _rewrite(meaning, found) for var_id, meaning in found.items()}


def _reference(variable: dict[str, Any]) -> dict[str, Any]:
    return {"type": "reference", "name": variable["name"], "id": variable["id"]}


def _attribute(variable: dict[str, Any], path: Any) -> dict[str, Any] | None:
    """``<variable>.<path>``, or None when *path* is not a list of names."""
    if not isinstance(path, list) or not path or not all(isinstance(name, str) for name in path):
        return None
    access = _reference(variable)
    for name in path:
        access = {"type": "attribute access", "name": name, "subNodes": [access]}
    return access


def _rewrite(value: Any, meanings: dict[int, dict[str, Any]]) -> Any:
    if isinstance(value, list):
        return [_rewrite(item, meanings) for item in value]
    if not isinstance(value, dict):
        return value
    if value.get("type") == "reference" and type(value.get("id")) is int and value["id"] in meanings:
        return meanings[value["id"]]
    return {key: _rewrite(item, meanings) for key, item in value.items()}
