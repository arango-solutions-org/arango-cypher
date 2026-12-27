"""Layer 5 refuses plan nodes it does not check, in a schema with tenant data.

``tenant_plan_nodes.find_unchecked_node`` names the first node that is
neither checked by the walk nor a pass-through; ``validate_plan`` refuses it
with ``UNCHECKED_PLAN_NODE``. A 3.12 ``JoinNode`` is checked through the index
lookups it merges (``join_members``). The plan shapes are the ones a real
EXPLAIN gives (``tests/integration/test_tenant_plan_nodes_live.py`` pins
them on ArangoDB 3.11 and 3.12).
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_cypher.tenant_plan_nodes import (
    CHECKED_NODE_TYPES,
    PASS_THROUGH_NODE_TYPES,
    find_unchecked_node,
    join_members,
)
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import (
    _calc_eq_attr_bindvar,
    _call_validate,
    _FakeSession,
    _filter_node,
    _global_only_manifest,
    _manifest,
    _return_node,
    _sharding_profile,
    _singleton_node,
    _wrap_plan,
)


def _calc(nid: int) -> dict[str, Any]:
    return {
        "type": "CalculationNode",
        "id": nid,
        "outVariable": {"name": f"_calc{nid}", "id": 200 + nid},
        "expression": {"type": "value", "value": "Employee/b1"},
    }


def _write(node_type: str, collection: str = "Employee") -> dict[str, Any]:
    return {
        "type": node_type,
        "id": 3,
        "collection": collection,
        "inDocVariable": {"name": "_calc2", "id": 202},
    }


def _eq(var: str, attr: str, rhs: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "compare ==",
        "subNodes": [
            {"type": "attribute access", "name": attr, "subNodes": [{"type": "reference", "name": var}]},
            rhs,
        ],
    }


_TENANT = {"type": "parameter", "name": "tenantId"}


def _dnf(*conjuncts: dict[str, Any]) -> dict[str, Any]:
    return {"type": "n-ary or", "subNodes": [{"type": "n-ary and", "subNodes": list(conjuncts)}]}


def _join(*infos: dict[str, Any]) -> dict[str, Any]:
    return {"type": "JoinNode", "id": 2, "indexInfos": list(infos)}


def _info(collection: str, var: str, var_id: int, *conjuncts: dict[str, Any]) -> dict[str, Any]:
    return {
        "collection": collection,
        "outVariable": {"name": var, "id": var_id},
        "condition": _dnf(*conjuncts),
    }


def _refused(plan: dict[str, Any], code: str, **kwargs: Any) -> TenantScopeViolation:
    with pytest.raises(TenantScopeViolation) as exc_info:
        _call_validate(plan=plan, **kwargs)
    assert exc_info.value.code == code
    return exc_info.value


class TestFindUncheckedNode:
    def test_a_read_only_plan_has_none(self) -> None:
        nodes = [
            {"type": t, "id": i} for i, t in enumerate(sorted(PASS_THROUGH_NODE_TYPES | CHECKED_NODE_TYPES))
        ]
        nodes = [n for n in nodes if n["type"] not in {"JoinNode", "SubqueryNode"}]
        assert find_unchecked_node(nodes) is None

    @pytest.mark.parametrize(
        "node_type",
        [
            "UpdateNode",
            "RemoveNode",
            "InsertNode",
            "ReplaceNode",
            "UpsertNode",
            "SingleRemoteOperationNode",
            "MultipleRemoteModificationNode",
            "ShortestPathNode",
            "EnumeratePathsNode",
            "EnumerateViewNode",
            "EnumerateNearVectorNode",
            "IndexCollectNode",
            "SomeNodeALaterArangoDBAdds",
        ],
    )
    def test_any_other_node_is_named(self, node_type: str) -> None:
        found = find_unchecked_node([_singleton_node(), {"type": node_type, "id": 2}])
        assert found is not None
        assert (found.node_type, found.code) == (node_type, "UNCHECKED_PLAN_NODE")
        assert node_type in found.message

    def test_a_node_without_a_type_is_named(self) -> None:
        found = find_unchecked_node([{"id": 2}])
        assert found is not None and found.node_type == "None"

    def test_a_subquery_body_is_searched(self) -> None:
        sub = {
            "type": "SubqueryNode",
            "id": 2,
            "subquery": {"nodes": [_singleton_node(), _write("RemoveNode")]},
        }
        found = find_unchecked_node([_singleton_node(), sub])
        assert found is not None and found.node_type == "RemoveNode"

    def test_a_join_it_cannot_read_is_named(self) -> None:
        assert find_unchecked_node([{"type": "JoinNode", "id": 2}]) is not None
        assert find_unchecked_node([_join({"collection": "Employee"})]) is not None
        assert (
            find_unchecked_node([_join(_info("Employee", "e", 0, _eq("e", "TENANT_HEX_ID", _TENANT)))])
            is None
        )


class TestJoinMembers:
    def test_each_index_lookup_is_shaped_as_an_index_node(self) -> None:
        tenant = _eq("e", "TENANT_HEX_ID", _TENANT)
        join = _join(_info("Employee", "e", 0, tenant), {**_info("Tenant", "t", 1), "filter": tenant})
        members = join_members(join)
        assert members is not None
        assert [(m["type"], m["collection"], m["outVariable"]["name"]) for m in members] == [
            ("IndexNode", "Employee", "e"),
            ("IndexNode", "Tenant", "t"),
        ]
        assert members[0]["condition"] == _dnf(tenant)
        assert "filter" not in members[0] and members[1]["filter"] == tenant

    @pytest.mark.parametrize(
        "infos",
        [
            None,
            [],
            ["not-a-dict"],
            [{"outVariable": {"name": "e"}}],
            [{"collection": "Employee", "outVariable": {}}],
        ],
    )
    def test_an_unreadable_join_has_none(self, infos: Any) -> None:
        assert join_members({"type": "JoinNode", "id": 2, "indexInfos": infos}) is None


class TestValidatePlanRefusesUncheckedNodes:
    @pytest.mark.parametrize(
        "node_type", ["UpdateNode", "RemoveNode", "InsertNode", "ReplaceNode", "UpsertNode"]
    )
    def test_a_write_by_key_is_refused(self, node_type: str) -> None:
        # UPDATE 'b1' WITH {} IN Employee RETURN OLD: no scan in the plan.
        plan = _wrap_plan([_singleton_node(), _calc(2), _write(node_type), _return_node(nid=4)])
        violation = _refused(plan, "UNCHECKED_PLAN_NODE")
        assert node_type in str(violation)

    def test_a_write_after_a_scoped_scan_is_refused_too(self) -> None:
        scan = {
            "type": "EnumerateCollectionNode",
            "id": 2,
            "collection": "Employee",
            "outVariable": {"name": "doc", "id": 100},
        }
        plan = _wrap_plan(
            [
                _singleton_node(),
                scan,
                _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="TENANT_HEX_ID", bindvar="tenantId"),
                _filter_node(nid=4, calc_id=3),
                {**_write("UpdateNode"), "id": 5, "inDocVariable": {"name": "doc", "id": 100}},
            ]
        )
        _refused(plan, "UNCHECKED_PLAN_NODE")

    @pytest.mark.parametrize("node_type", ["ShortestPathNode", "EnumeratePathsNode", "EnumerateViewNode"])
    def test_a_path_search_or_view_is_refused(self, node_type: str) -> None:
        _refused(
            _wrap_plan([_singleton_node(), {"type": node_type, "id": 2}, _return_node(nid=3)]),
            "UNCHECKED_PLAN_NODE",
        )

    def test_a_schema_without_tenant_data_allows_writes(self) -> None:
        plan = _wrap_plan([_singleton_node(), _calc(2), _write("InsertNode", "Node")])
        _call_validate(
            plan=plan,
            bind_vars={},
            manifest=_global_only_manifest(),
            sharding_profile={},
            collection_to_entity={"Node": "ORG"},
            session=_FakeSession(tenant_id=None, tenant_key=None),
        )

    def test_an_admin_bypass_allows_writes(self) -> None:
        plan = _wrap_plan([_singleton_node(), _calc(2), _write("UpdateNode")])
        validate_plan(
            db=None,
            aql="hand-crafted",
            bind_vars={"tenantId": "tenant-A-uuid"},
            manifest=_manifest(),
            sharding_profile=_sharding_profile(),
            session=_FakeSession(is_admin=True),
            plan_override=plan,
            admin_bypass=True,
            bypass_reason="audit",
        )


class TestJoinNode:
    def _plan(self, join: dict[str, Any], *after: dict[str, Any]) -> dict[str, Any]:
        return _wrap_plan([_singleton_node(), join, *after, _return_node(nid=9)])

    def test_a_join_with_both_lookups_scoped_is_accepted(self) -> None:
        join = _join(
            _info("Employee", "a", 0, _eq("a", "TENANT_HEX_ID", _TENANT)),
            _info(
                "Employee", "b", 1, _eq("b", "TENANT_HEX_ID", _TENANT), _eq("b", "x", {"type": "reference"})
            ),
        )
        _call_validate(plan=self._plan(join))

    def test_a_join_with_one_lookup_unscoped_is_refused(self) -> None:
        join = _join(
            _info("Employee", "a", 0, _eq("a", "TENANT_HEX_ID", _TENANT)),
            _info("Employee", "b", 1, _eq("b", "x", {"type": "reference"})),
        )
        violation = _refused(self._plan(join), "INDEX_MISSING_TENANT_PREDICATE")
        assert "Employee" in str(violation)

    def test_a_tenant_filter_directly_after_the_join_scopes_a_lookup(self) -> None:
        join = _join(
            _info("Employee", "a", 0, _eq("a", "TENANT_HEX_ID", _TENANT)),
            _info("Employee", "doc", 100, _eq("doc", "x", {"type": "reference"})),
        )
        calc = _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="TENANT_HEX_ID", bindvar="tenantId")
        _call_validate(plan=self._plan(join, calc, _filter_node(nid=4, calc_id=3)))

    def test_a_join_needs_the_session_tenant(self) -> None:
        join = _join(_info("Employee", "a", 0, _eq("a", "TENANT_HEX_ID", _TENANT)))
        _refused(self._plan(join), "NO_SESSION_TENANT", session=_FakeSession(tenant_id=None))
