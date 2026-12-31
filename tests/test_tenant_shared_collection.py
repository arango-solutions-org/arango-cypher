"""A collection several entities share is guarded for the rows that need it most.

In an LPG mapping several entities live in one collection. The tenant
layers know a collection only through ``collection_to_entity``
(``service.safe_exec._collection_to_entity_map``), so a shared collection
must map to the entity whose rows need the most guarding — a tenant-scoped
one, then the tenant root — and never to whichever entity the mapping
happens to list last. The live counterpart is
``tests/integration/test_tenant_shared_collection_live.py``.
"""

from __future__ import annotations

from itertools import permutations
from types import SimpleNamespace
from typing import Any

import pytest

from arango_cypher.nl2cypher.tenant_scope import EntityTenantRole
from arango_cypher.service.safe_exec import _build_validator_inputs
from arango_cypher.tenant_plan_collections import collection_role
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan

_ENTITIES: dict[str, dict[str, Any]] = {
    "Tenant": {"labels": ["Tenant"], "name": "Tenant", "properties": [{"name": "name"}]},
    "Employee": {
        "labels": ["Employee"],
        "name": "Employee",
        "properties": [{"name": "tenant_id"}, {"name": "name"}],
    },
    "Country": {"labels": ["Country"], "name": "Country", "properties": [{"name": "name"}]},
}


def lpg_mapping(order: tuple[str, ...], *, collection: str = "nodes") -> dict[str, Any]:
    """An LPG mapping whose entities, listed in *order*, all live in *collection*."""
    return {
        "conceptualSchema": {
            "entities": [_ENTITIES[e] for e in order],
            "relationships": [
                {"type": "EMPLOYS", "fromEntity": "Tenant", "toEntity": "Employee", "properties": []}
            ],
        },
        "physicalMapping": {
            "entities": {
                e: {"collectionName": collection, "style": "LABEL", "typeField": "type", "typeValue": e}
                for e in order
            },
            "relationships": {
                "EMPLOYS": {
                    "edgeCollectionName": "edges",
                    "style": "GENERIC_WITH_TYPE",
                    "typeField": "type",
                    "typeValue": "EMPLOYS",
                }
            },
        },
    }


_ALL_ORDERS = list(permutations(("Tenant", "Employee", "Country")))


def _ids(order: tuple[str, ...]) -> str:
    return "-".join(order)


@pytest.mark.parametrize("order", _ALL_ORDERS, ids=_ids)
def test_a_shared_collection_maps_to_its_tenant_scoped_entity_in_any_order(order: tuple[str, ...]) -> None:
    manifest, _, coll_to_entity = _build_validator_inputs(lpg_mapping(order))

    assert manifest is not None
    assert coll_to_entity["nodes"] == "Employee"
    assert collection_role("nodes", manifest, coll_to_entity) is EntityTenantRole.TENANT_SCOPED


@pytest.mark.parametrize("order", list(permutations(("Tenant", "Country"))), ids=_ids)
def test_the_tenant_root_wins_over_global_data(order: tuple[str, ...]) -> None:
    mapping = lpg_mapping(order)
    mapping["conceptualSchema"]["relationships"] = []
    mapping["physicalMapping"]["relationships"] = {}
    manifest, _, coll_to_entity = _build_validator_inputs(mapping)

    assert manifest is not None
    assert coll_to_entity["nodes"] == "Tenant"
    assert collection_role("nodes", manifest, coll_to_entity) is EntityTenantRole.TENANT_ROOT


def test_entities_in_their_own_collections_keep_their_own_roles() -> None:
    mapping = lpg_mapping(("Tenant", "Employee", "Country"))
    for entity, entry in mapping["physicalMapping"]["entities"].items():
        entry["collectionName"] = entity.lower()
    manifest, _, coll_to_entity = _build_validator_inputs(mapping)

    assert manifest is not None
    assert coll_to_entity == {"tenant": "Tenant", "employee": "Employee", "country": "Country"}
    assert collection_role("country", manifest, coll_to_entity) is EntityTenantRole.GLOBAL


def _scan(filter_expr: dict[str, Any]) -> dict[str, Any]:
    """The EXPLAIN plan of ``FOR n IN nodes FILTER <filter_expr> RETURN n``,
    the filter fused into the scan as the optimizer does."""
    return {
        "nodes": [
            {"type": "SingletonNode", "id": 1, "dependencies": []},
            {
                "type": "EnumerateCollectionNode",
                "id": 2,
                "dependencies": [1],
                "collection": "nodes",
                "outVariable": {"id": 0, "name": "n"},
                "filter": filter_expr,
            },
            {"type": "ReturnNode", "id": 3, "dependencies": [2], "inVariable": {"id": 0, "name": "n"}},
        ]
    }


def _eq(attr: str, rhs: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "compare ==",
        "subNodes": [
            {
                "type": "attribute access",
                "name": attr,
                "subNodes": [{"type": "reference", "name": "n", "id": 0}],
            },
            rhs,
        ],
    }


_TYPE_IS_EMPLOYEE = _eq("type", {"type": "value", "value": "Employee"})
_TENANT_IS_MINE = _eq("tenant_id", {"type": "parameter", "name": "tenantId"})
_SESSION = SimpleNamespace(token="session-A", tenant_id="tenant-A", tenant_key="tenant-A", is_admin=False)


def _validate(order: tuple[str, ...], plan: dict[str, Any], bind_vars: dict[str, Any]) -> None:
    manifest, sharding_profile, coll_to_entity = _build_validator_inputs(lpg_mapping(order))
    validate_plan(
        db=None,
        aql="FOR n IN nodes FILTER … RETURN n",
        bind_vars=bind_vars,
        manifest=manifest,
        sharding_profile=sharding_profile,
        collection_to_entity=coll_to_entity,
        session=_SESSION,
        plan_override=plan,
    )


@pytest.mark.parametrize("order", _ALL_ORDERS, ids=_ids)
def test_an_unscoped_scan_of_the_shared_collection_is_refused_in_any_order(order: tuple[str, ...]) -> None:
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(order, _scan(_TYPE_IS_EMPLOYEE), {})
    assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"


@pytest.mark.parametrize("order", _ALL_ORDERS, ids=_ids)
def test_a_scan_scoped_to_the_tenant_is_accepted_in_any_order(order: tuple[str, ...]) -> None:
    scoped = {"type": "logical and", "subNodes": [_TYPE_IS_EMPLOYEE, _TENANT_IS_MINE]}
    _validate(order, _scan(scoped), {"tenantId": "tenant-A"})
