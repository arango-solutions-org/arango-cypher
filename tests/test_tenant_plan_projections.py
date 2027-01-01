"""Layers 4 and 5 read a 3.12 plan's loaded attributes as attributes.

3.12 loads ``s.TENANT_HEX_ID`` into a variable of its own and compares that
in a FILTER it does not fuse into the scan
(``tenant_plan_projections.resolve_loaded_attributes``). The plan shapes are
the ones a real EXPLAIN gives
(``tests/integration/test_tenant_projections_live.py`` runs the queries on
ArangoDB).
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import pytest

from arango_cypher.tenant_ast_aql import inject_tenant_scope
from arango_cypher.tenant_plan_projections import resolve_loaded_attributes
from arango_cypher.tenant_plan_validator import TenantScopeViolation
from tests.test_tenant_plan_validator import (
    _call_validate,
    _manifest,
    _return_node,
    _sharding_profile,
    _singleton_node,
    _wrap_plan,
)

_FIELD = "TENANT_HEX_ID"
_TENANT = {"type": "parameter", "name": "tenantId"}


def _var(var_id: int, name: str | None = None) -> dict[str, Any]:
    return {"id": var_id, "name": name or str(var_id)}


def _ref(var_id: int, name: str | None = None) -> dict[str, Any]:
    return {"type": "reference", **_var(var_id, name)}


def _attr(base: dict[str, Any], *path: str) -> dict[str, Any]:
    for name in path:
        base = {"type": "attribute access", "name": name, "subNodes": [base]}
    return base


def _eq(lhs: dict[str, Any], rhs: dict[str, Any]) -> dict[str, Any]:
    return {"type": "compare ==", "subNodes": [lhs, rhs]}


def _loads(*loaded: tuple[int, list[str]]) -> list[dict[str, Any]]:
    return [{"path": path, "variable": _var(var_id)} for var_id, path in loaded]


def _scan(**extra: Any) -> dict[str, Any]:
    return {
        "type": "EnumerateCollectionNode",
        "id": 2,
        "collection": "Asset",
        "outVariable": _var(0, "s"),
        **extra,
    }


def _lookup(**extra: Any) -> dict[str, Any]:
    by_name = _eq(_attr(_ref(0, "s"), "name"), {"type": "value", "value": "b1"})
    condition = {"type": "n-ary or", "subNodes": [{"type": "n-ary and", "subNodes": [by_name]}]}
    return {**_scan(**extra), "type": "IndexNode", "condition": condition}


def _fetch(**extra: Any) -> dict[str, Any]:
    """The MaterializeNode of a document fetched late: ``s`` becomes ``8``."""
    return {
        "type": "MaterializeNode",
        "id": 3,
        "collection": "Asset",
        "outVariable": _var(8),
        "oldDocVariable": _var(0, "s"),
        **extra,
    }


def _filtered(*before: dict[str, Any], test: dict[str, Any]) -> dict[str, Any]:
    """*before*, then ``FILTER <test>``."""
    calc = {"type": "CalculationNode", "id": 10, "outVariable": _var(1), "expression": test}
    test_it = {"type": "FilterNode", "id": 11, "inVariable": _var(1)}
    return _wrap_plan([_singleton_node(), *before, calc, test_it, _return_node(nid=12)])


_OTHER = _eq(_ref(6), {"type": "value", "value": "b1"})
_LOADED = _loads((4, [_FIELD]), (6, ["name"]))

_SCOPED = {
    "scan": _filtered(_scan(projections=_LOADED), test=_eq(_ref(4), _TENANT)),
    "index": _filtered(_lookup(projections=_LOADED), test=_eq(_ref(4), _TENANT)),
    "value first": _filtered(_scan(projections=_LOADED), test=_eq(_TENANT, _ref(4))),
    "and": _filtered(
        _scan(projections=_LOADED),
        test={"type": "logical and", "subNodes": [_eq(_ref(4), _TENANT), _OTHER]},
    ),
    "fetched late": _filtered(_lookup(), _fetch(), test=_eq(_attr(_ref(8), _FIELD), _TENANT)),
    "fetched late and loaded": _filtered(
        _lookup(), _fetch(projections=_loads((13, [_FIELD]))), test=_eq(_ref(13), _TENANT)
    ),
}

_UNSCOPED = {
    "or": _filtered(
        _scan(projections=_LOADED),
        test={"type": "logical or", "subNodes": [_eq(_ref(4), _TENANT), _OTHER]},
    ),
    "another field": _filtered(_scan(projections=_LOADED), test=_eq(_ref(6), _TENANT)),
    "nested field of that name": _filtered(
        _scan(projections=_loads((4, ["owner", _FIELD]))), test=_eq(_ref(4), _TENANT)
    ),
    "a field of the tenant field": _filtered(
        _scan(projections=_loads((4, [_FIELD, "x"]))), test=_eq(_ref(4), _TENANT)
    ),
    "a variable nothing loads": _filtered(_scan(projections=_LOADED), test=_eq(_ref(99), _TENANT)),
    "two loads of one id": _filtered(
        _scan(projections=_loads((4, [_FIELD]), (4, ["name"]))), test=_eq(_ref(4), _TENANT)
    ),
    "an id another node defines": _filtered(
        _scan(projections=_LOADED),
        {"type": "IndexNode", "collection": "Country", "id": 5, "outVariable": _var(4, "c")},
        test=_eq(_ref(4), _TENANT),
    ),
    "another variable's field": _filtered(
        {
            "type": "EnumerateCollectionNode",
            "id": 5,
            "collection": "Country",
            "outVariable": _var(20, "c"),
            "projections": _loads((21, [_FIELD])),
        },
        _scan(projections=_LOADED),
        test=_eq(_ref(21), _TENANT),
    ),
    "fetched from an unnamed variable": _filtered(
        _lookup(), _fetch(oldDocVariable=None), test=_eq(_attr(_ref(8), _FIELD), _TENANT)
    ),
}


def _rewrite(plan: dict[str, Any]) -> str:
    aql, _, _ = inject_tenant_scope(
        db=None,
        aql="FOR s IN Asset RETURN s",
        bind_vars={"tenantId": "tenant-A-uuid"},
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        tenant_id="tenant-A-uuid",
        tenant_key="tenant-A-uuid",
        plan_override=plan,
    )
    return aql


@pytest.mark.parametrize("plan", _SCOPED.values(), ids=_SCOPED.keys())
def test_a_filter_on_the_loaded_tenant_field_scopes(plan: dict[str, Any]) -> None:
    _call_validate(plan=plan)
    assert _rewrite(plan) == "FOR s IN Asset RETURN s"


@pytest.mark.parametrize("plan", _UNSCOPED.values(), ids=_UNSCOPED.keys())
def test_any_other_loaded_value_does_not(plan: dict[str, Any]) -> None:
    with pytest.raises(TenantScopeViolation):
        _call_validate(plan=plan)
    assert f"FILTER s.{_FIELD} == @tenantId" in _rewrite(plan)


def test_another_tenants_literal_is_named_as_such() -> None:
    plan = _filtered(
        _scan(projections=_LOADED), test=_eq(_ref(4), {"type": "value", "value": "tenant-B-uuid"})
    )
    with pytest.raises(TenantScopeViolation) as refused:
        _call_validate(plan=plan)
    assert refused.value.code == "LITERAL_TENANT_PREDICATE"


def test_a_subquery_body_and_a_join_are_resolved() -> None:
    join = {
        "type": "JoinNode",
        "id": 2,
        "indexInfos": [
            {"collection": "Asset", "outVariable": _var(0, "s"), "projections": _loads((4, [_FIELD]))},
            {"collection": "Employee", "outVariable": _var(1, "e"), "projections": _loads((5, ["name"]))},
        ],
    }
    calc = {"type": "CalculationNode", "id": 3, "outVariable": _var(7), "expression": _eq(_ref(4), _ref(5))}
    resolved = resolve_loaded_attributes(
        {"nodes": [{"type": "SubqueryNode", "subquery": {"nodes": [join, calc]}}]}
    )
    expression = resolved["nodes"][0]["subquery"]["nodes"][1]["expression"]
    assert expression == _eq(_attr(_ref(0, "s"), _FIELD), _attr(_ref(1, "e"), "name"))


def test_the_plan_passed_in_is_left_alone() -> None:
    plan = {"nodes": [_scan(projections=_LOADED), {"type": "CalculationNode", "expression": _ref(4)}]}
    before = copy.deepcopy(plan)
    assert resolve_loaded_attributes(plan) != before
    assert plan == before


@pytest.mark.parametrize(
    "projections",
    [
        [_FIELD, "name"],  # 3.11: plain paths
        [],
        None,
        "x",
        [{"path": [_FIELD]}],
        [{"path": [_FIELD], "variable": {"name": "4"}}],
        [{"path": [_FIELD], "variable": {"name": "4", "id": True}}],
        [{"path": [], "variable": _var(4)}],
        [{"path": _FIELD, "variable": _var(4)}],
        [{"path": [1], "variable": _var(4)}],
    ],
)
def test_projections_without_variables_or_malformed_change_nothing(projections: Any) -> None:
    plan = {"nodes": [_scan(projections=projections), {"type": "CalculationNode", "expression": _ref(4)}]}
    assert resolve_loaded_attributes(plan) is plan


def test_the_audit_digest_is_of_the_plan_arangodb_gave() -> None:
    plan = _UNSCOPED["or"]
    with pytest.raises(TenantScopeViolation) as refused:
        _call_validate(plan=plan)
    as_given = json.dumps(plan, sort_keys=True, default=str)
    assert refused.value.plan_digest == hashlib.sha256(as_given.encode()).hexdigest()
