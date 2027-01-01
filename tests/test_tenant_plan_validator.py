"""Layer 5 / Wave 7 part 3 — EXPLAIN-plan validator (the security boundary).

This is the most important test suite in the multi-tenant Phase 1 PR
(per ``docs/multitenant_prd.md`` §8.6: "the validator's correctness is
defined by these tests; any ambiguity in the pipeline is pushed into
'is the test expressing the right intent?' rather than 'does the
validator have the right heuristic?'").

Every test takes a hand-crafted EXPLAIN-plan fragment and asserts the
validator accepts or refuses it. No live ArangoDB. The ``db`` argument
is bypassed via ``plan_override`` so the round-trip is deterministic.

Coverage map (PRD §8.6 + Wave 7 prompt):

* ``EnumerateCollectionNode`` over a tenant-scoped collection:
    * no filter → ``UNCONSTRAINED_COLLECTION_SCAN``
    * literal-string predicate → ``LITERAL_TENANT_PREDICATE``
    * ``@tenantId`` bind-var predicate → accepted
* ``IndexNode``:
    * keyed by ``smartGraphAttribute == @tenantId`` → accepted
    * keyed only by ``_key`` with no tenant predicate → rejected
    * tenant-root index lookup keyed by ``_key == @tenantKey`` → accepted
* ``TraversalNode``:
    * satellite-only vertex collections → accepted
    * ``options.prune`` references ``@tenantId`` → accepted
    * graphName resolves to a disjoint smartgraph → accepted
    * none of the above → ``UNCONSTRAINED_TRAVERSAL``
* Subqueries: recursion catches an unconstrained inner scan.
* Bind-var sanity:
    * ``session.tenant_id`` is None and plan touches a TENANT_SCOPED
      collection → ``NO_SESSION_TENANT``
    * ``bind_vars['tenantId'] != session.tenant_id`` →
      ``TENANT_BIND_MISMATCH``
* Audit:
    * every accept emits a ``TENANT_SCOPE_OK`` log with both digests
    * every refuse emits a ``TENANT_SCOPE_VIOLATION`` log
* Defence in depth:
    * every accept case is re-run with a deliberately-wrong session
      tenant and asserts the bind-var check dominates.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from arango_cypher.nl2cypher.tenant_scope import (
    EntityScope,
    EntityTenantRole,
    TenantScopeManifest,
)
from arango_cypher.tenant_plan_validator import (
    TenantScopeViolation,
    guarding_filter_exprs,
    validate_plan,
)

# ---------------------------------------------------------------------------
# Fixtures: hand-crafted manifest, sharding profile, and plan fragments
# ---------------------------------------------------------------------------


@dataclass
class _FakeSession:
    token: str = "session-A-TOKEN"
    tenant_id: str | None = "tenant-A-uuid"
    tenant_key: str | None = "tenant-A-uuid"
    is_admin: bool = False


def _manifest() -> TenantScopeManifest:
    """Manifest with one TENANT_ROOT (Tenant), two TENANT_SCOPED
    entities (Employee with denorm field, Asset traversal-only) and one
    GLOBAL (Country).
    """
    return TenantScopeManifest(
        tenant_entity="Tenant",
        entities={
            "Tenant": EntityScope(
                role=EntityTenantRole.TENANT_ROOT,
                denorm_field=None,
                reachable_from_tenant=True,
            ),
            "Employee": EntityScope(
                role=EntityTenantRole.TENANT_SCOPED,
                denorm_field="TENANT_HEX_ID",
                reachable_from_tenant=True,
            ),
            "Asset": EntityScope(
                role=EntityTenantRole.TENANT_SCOPED,
                denorm_field=None,
                reachable_from_tenant=True,
                scoping_path=("TENANTOWNSASSET",),
            ),
            "Country": EntityScope(
                role=EntityTenantRole.GLOBAL,
                denorm_field=None,
                reachable_from_tenant=False,
            ),
        },
    )


def _sharding_profile() -> dict[str, Any]:
    return {
        "style": "DisjointSmartGraph",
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
                "isDisjoint": True,
                "vertexCollections": ["Tenant", "Employee", "Asset"],
                "edgeCollections": ["TENANTOWNSEMPLOYEE", "TENANTOWNSASSET"],
            },
            {
                "name": "CountryGraph",
                "smartGraphAttribute": "_key",
                "isDisjoint": False,
                "vertexCollections": ["Country"],
            },
        ],
    }


def _enum_node(
    *,
    nid: int,
    collection: str,
    outvar: str = "doc",
    outvar_id: int = 100,
) -> dict[str, Any]:
    return {
        "type": "EnumerateCollectionNode",
        "id": nid,
        "collection": collection,
        "outVariable": {"name": outvar, "id": outvar_id},
    }


def _calc_eq_attr_bindvar(
    *,
    nid: int,
    var_name: str,
    attr: str,
    bindvar: str,
) -> dict[str, Any]:
    return {
        "type": "CalculationNode",
        "id": nid,
        "outVariable": {"name": f"_calc{nid}", "id": 200 + nid},
        "expression": {
            "type": "compare ==",
            "subNodes": [
                {
                    "type": "attribute access",
                    "name": attr,
                    "subNodes": [
                        {"type": "reference", "name": var_name, "id": 100},
                    ],
                },
                {"type": "parameter", "name": bindvar},
            ],
        },
    }


def _calc_eq_attr_literal(
    *,
    nid: int,
    var_name: str,
    attr: str,
    literal: str,
) -> dict[str, Any]:
    return {
        "type": "CalculationNode",
        "id": nid,
        "outVariable": {"name": f"_calc{nid}", "id": 200 + nid},
        "expression": {
            "type": "compare ==",
            "subNodes": [
                {
                    "type": "attribute access",
                    "name": attr,
                    "subNodes": [
                        {"type": "reference", "name": var_name, "id": 100},
                    ],
                },
                {"type": "value", "value": literal},
            ],
        },
    }


def _filter_node(*, nid: int, calc_id: int) -> dict[str, Any]:
    return {
        "type": "FilterNode",
        "id": nid,
        "inVariable": {"name": f"_calc{calc_id}", "id": 200 + calc_id},
    }


def _return_node(*, nid: int) -> dict[str, Any]:
    return {"type": "ReturnNode", "id": nid}


def _singleton_node() -> dict[str, Any]:
    return {"type": "SingletonNode", "id": 1}


def _wrap_plan(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"nodes": nodes}


def _call_validate(
    *,
    plan: dict[str, Any],
    bind_vars: dict[str, Any] | None = None,
    session: _FakeSession | None = None,
    manifest: TenantScopeManifest | None = None,
    sharding_profile: dict[str, Any] | None = None,
    collection_to_entity: dict[str, str] | None = None,
) -> None:
    validate_plan(
        db=None,
        aql="hand-crafted",
        bind_vars=bind_vars if bind_vars is not None else {"tenantId": "tenant-A-uuid"},
        manifest=manifest if manifest is not None else _manifest(),
        sharding_profile=sharding_profile if sharding_profile is not None else _sharding_profile(),
        collection_to_entity=collection_to_entity,
        session=session if session is not None else _FakeSession(),
        plan_override=plan,
    )


# ---------------------------------------------------------------------------
# EnumerateCollectionNode tests
# ---------------------------------------------------------------------------


class TestEnumerateCollection:
    def test_satellite_only_query_accepted_without_tenant_binding(self) -> None:
        plan = _wrap_plan([_singleton_node(), _enum_node(nid=2, collection="Country"), _return_node(nid=3)])
        # No bind-var, no session tenant — still accepted because the
        # plan touches no tenant-scoped collections.
        _call_validate(
            plan=plan,
            bind_vars={},
            session=_FakeSession(tenant_id=None, tenant_key=None),
        )

    def test_scan_without_tenant_filter_rejected(self) -> None:
        plan = _wrap_plan([_singleton_node(), _enum_node(nid=2, collection="Employee"), _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"
        assert "Employee" in exc_info.value.message

    def test_scan_with_literal_tenant_predicate_rejected(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Employee"),
                _calc_eq_attr_literal(nid=3, var_name="doc", attr="TENANT_HEX_ID", literal="tenant-A-uuid"),
                _filter_node(nid=4, calc_id=3),
                _return_node(nid=5),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "LITERAL_TENANT_PREDICATE"
        assert "tenant-A-uuid" in exc_info.value.message

    def test_scan_with_bindvar_tenant_predicate_accepted(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Employee"),
                _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="TENANT_HEX_ID", bindvar="tenantId"),
                _filter_node(nid=4, calc_id=3),
                _return_node(nid=5),
            ]
        )
        _call_validate(plan=plan)

    def test_scan_with_bindvar_predicate_but_wrong_session_tenant_rejected(self) -> None:
        """Defence in depth: bind-var matches plan but mismatches session."""
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Employee"),
                _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="TENANT_HEX_ID", bindvar="tenantId"),
                _filter_node(nid=4, calc_id=3),
                _return_node(nid=5),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(
                plan=plan,
                bind_vars={"tenantId": "tenant-B-uuid"},
                session=_FakeSession(tenant_id="tenant-A-uuid"),
            )
        assert exc_info.value.code == "TENANT_BIND_MISMATCH"

    def test_no_session_tenant_with_tenant_scoped_scan_rejected(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Employee"),
                _return_node(nid=3),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(
                plan=plan,
                bind_vars={},
                session=_FakeSession(tenant_id=None, tenant_key=None),
            )
        assert exc_info.value.code == "NO_SESSION_TENANT"

    def test_predicate_against_wrong_variable_does_not_count(self) -> None:
        """A predicate on a different document variable must not be
        accepted as scope for the tenant-scoped enum we care about.
        """
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Employee", outvar="emp"),
                _calc_eq_attr_bindvar(
                    nid=3,
                    var_name="other_var",
                    attr="TENANT_HEX_ID",
                    bindvar="tenantId",
                ),
                _filter_node(nid=4, calc_id=3),
                _return_node(nid=5),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"


class TestOnlyAFilterDirectlyAfterTheAccessScopesIt:
    """A tenant test scopes a scan only when a FILTER tests it before
    anything else reads the rows. Real EXPLAIN shapes: ``LET m = <test>
    FILTER NOT m SORT m`` keeps ``m`` as a calculation the FILTER negates,
    and ``SORT … LIMIT 1 FILTER <test>`` keeps the FILTER behind the
    LIMIT, which has already picked a row from every tenant's data."""

    def _scan_then(self, *nodes: dict[str, Any]) -> dict[str, Any]:
        return _wrap_plan(
            [_singleton_node(), _enum_node(nid=2, collection="Employee"), *nodes, _return_node(nid=99)]
        )

    @staticmethod
    def _tenant_calc(nid: int = 3) -> dict[str, Any]:
        return _calc_eq_attr_bindvar(nid=nid, var_name="doc", attr="TENANT_HEX_ID", bindvar="tenantId")

    def _refused(self, plan: dict[str, Any], code: str = "UNCONSTRAINED_COLLECTION_SCAN") -> None:
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == code

    def test_a_tenant_test_no_filter_reads_is_refused(self) -> None:
        self._refused(self._scan_then(self._tenant_calc(), {"type": "SortNode", "id": 4}))

    def test_a_negated_tenant_test_is_refused(self) -> None:
        negated = {
            "type": "CalculationNode",
            "id": 4,
            "outVariable": {"name": "_calc4", "id": 204},
            "expression": {"type": "unary not", "subNodes": [{"type": "reference", "name": "_calc3"}]},
        }
        self._refused(
            self._scan_then(
                self._tenant_calc(), negated, _filter_node(nid=5, calc_id=4), {"type": "SortNode", "id": 6}
            )
        )

    @pytest.mark.parametrize(
        "between",
        [
            {"type": "SortNode", "id": 3},
            {"type": "LimitNode", "id": 3},
            {"type": "CollectNode", "id": 3},
            {"type": "SubqueryStartNode", "id": 3},
            _enum_node(nid=3, collection="Country", outvar="c", outvar_id=101),
        ],
        ids=["sort", "limit", "collect", "subquery", "another-loop"],
    )
    def test_a_filter_behind_a_node_that_reads_the_rows_is_refused(self, between: dict[str, Any]) -> None:
        self._refused(self._scan_then(between, self._tenant_calc(nid=4), _filter_node(nid=5, calc_id=4)))

    def test_a_filter_after_other_calculations_and_filters_is_accepted(self) -> None:
        other = _calc_eq_attr_literal(nid=3, var_name="doc", attr="name", literal="x")
        _call_validate(
            plan=self._scan_then(
                other,
                _filter_node(nid=4, calc_id=3),
                self._tenant_calc(nid=5),
                _filter_node(nid=6, calc_id=5),
            )
        )

    def test_a_filter_behind_the_optimizers_no_results_node_is_accepted(self) -> None:
        # FILTER t == @tenantId FILTER t == 'tenant-B-uuid': EXPLAIN puts a
        # NoResultsNode between the scan and the contradicting filters.
        _call_validate(
            plan=self._scan_then(
                {"type": "NoResultsNode", "id": 3}, self._tenant_calc(nid=4), _filter_node(nid=5, calc_id=4)
            )
        )

    def test_an_index_with_the_tenant_test_only_computed_is_refused(self) -> None:
        index = {
            "type": "IndexNode",
            "id": 2,
            "collection": "Employee",
            "outVariable": {"name": "doc", "id": 100},
            "condition": {},
        }
        plan = _wrap_plan([_singleton_node(), index, self._tenant_calc(), _return_node(nid=99)])
        self._refused(plan, "INDEX_MISSING_TENANT_PREDICATE")

    def test_a_tenant_root_key_test_no_filter_reads_is_refused(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Tenant"),
                _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="_key", bindvar="tenantKey"),
                _return_node(nid=99),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={"tenantId": "tenant-A-uuid", "tenantKey": "tenant-A-uuid"})
        assert exc_info.value.code == "TENANT_ROOT_UNCONSTRAINED"

    def test_a_tenant_root_key_filter_is_accepted(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Tenant"),
                _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="_key", bindvar="tenantKey"),
                _filter_node(nid=4, calc_id=3),
                _return_node(nid=99),
            ]
        )
        _call_validate(plan=plan, bind_vars={"tenantId": "tenant-A-uuid", "tenantKey": "tenant-A-uuid"})

    def test_the_helper_reads_only_the_run_after_the_node(self) -> None:
        scan = _enum_node(nid=2, collection="Employee")
        tenant = self._tenant_calc(nid=4)
        nodes = [_singleton_node(), self._tenant_calc(nid=3), _filter_node(nid=9, calc_id=3), scan, tenant]
        nodes.append(_filter_node(nid=5, calc_id=4))
        assert guarding_filter_exprs(nodes, scan) == [tenant["expression"]]
        assert guarding_filter_exprs(nodes, _enum_node(nid=2, collection="Employee")) == []


# ---------------------------------------------------------------------------
# IndexNode tests
# ---------------------------------------------------------------------------


class TestIndexNode:
    def _index_node(
        self,
        *,
        collection: str,
        outvar: str = "doc",
        condition: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "type": "IndexNode",
            "id": 2,
            "collection": collection,
            "outVariable": {"name": outvar, "id": 100},
            "condition": condition,
        }

    def test_index_keyed_by_smartgraph_attribute_accepted(self) -> None:
        node = self._index_node(
            collection="Employee",
            condition={
                "type": "compare ==",
                "subNodes": [
                    {
                        "type": "attribute access",
                        "name": "TENANT_HEX_ID",
                        "subNodes": [{"type": "reference", "name": "doc", "id": 100}],
                    },
                    {"type": "parameter", "name": "tenantId"},
                ],
            },
        )
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        _call_validate(plan=plan)

    @staticmethod
    def _eq(attr: str, rhs: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "compare ==",
            "subNodes": [
                {
                    "type": "attribute access",
                    "name": attr,
                    "subNodes": [{"type": "reference", "name": "doc", "id": 100}],
                },
                rhs,
            ],
        }

    def _on_name_index(self, fused_filter: dict[str, Any]) -> dict[str, Any]:
        """The shape a real EXPLAIN gives when the optimizer picks an index on
        another attribute: its equality is the condition and the tenant test
        is the filter fused into the node."""
        node = self._index_node(
            collection="Employee",
            condition={
                "type": "n-ary or",
                "subNodes": [
                    {"type": "n-ary and", "subNodes": [self._eq("name", {"type": "value", "value": "x"})]}
                ],
            },
        )
        node["filter"] = fused_filter
        return _wrap_plan([_singleton_node(), node, _return_node(nid=3)])

    def test_tenant_test_in_the_fused_filter_of_another_index_accepted(self) -> None:
        # Before: only the index condition was read, so this scoped query was
        # refused whenever the optimizer chose a non-tenant index.
        _call_validate(
            plan=self._on_name_index(self._eq("TENANT_HEX_ID", {"type": "parameter", "name": "tenantId"}))
        )

    def test_tenant_test_under_or_in_the_fused_filter_rejected(self) -> None:
        fused = {
            "type": "logical or",
            "subNodes": [
                self._eq("TENANT_HEX_ID", {"type": "parameter", "name": "tenantId"}),
                self._eq("name", {"type": "value", "value": "y"}),
            ],
        }
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=self._on_name_index(fused))
        assert exc_info.value.code == "INDEX_MISSING_TENANT_PREDICATE"

    def test_index_keyed_only_by_key_on_tenant_scoped_rejected(self) -> None:
        node = self._index_node(
            collection="Employee",
            condition={
                "type": "compare ==",
                "subNodes": [
                    {
                        "type": "attribute access",
                        "name": "_key",
                        "subNodes": [{"type": "reference", "name": "doc", "id": 100}],
                    },
                    {"type": "parameter", "name": "someKey"},
                ],
            },
        )
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "INDEX_MISSING_TENANT_PREDICATE"

    def test_tenant_root_index_keyed_by_tenant_key_accepted(self) -> None:
        node = self._index_node(
            collection="Tenant",
            condition={
                "type": "compare ==",
                "subNodes": [
                    {
                        "type": "attribute access",
                        "name": "_key",
                        "subNodes": [{"type": "reference", "name": "doc", "id": 100}],
                    },
                    {"type": "parameter", "name": "tenantKey"},
                ],
            },
        )
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        _call_validate(
            plan=plan,
            bind_vars={"tenantId": "tenant-A-uuid", "tenantKey": "tenant-A-uuid"},
        )

    @pytest.mark.parametrize(
        "key",
        [{"type": "parameter", "name": "tenantKey"}, {"type": "value", "value": "tenant-A-uuid"}],
        ids=["parameter", "resolved"],
    )
    def test_tenant_key_lookup_on_a_tenant_scoped_collection_is_refused(self, key: dict[str, Any]) -> None:
        """Only the tenant root may be read by the tenant key: elsewhere a
        document whose ``_key`` equals it may belong to any tenant. The live
        counterpart is in ``tests/integration/test_tenant_shared_collection_live.py``."""
        node = self._index_node(collection="Employee", condition=self._dnf([self._eq("_key", key)]))
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={"tenantId": "tenant-A-uuid", "tenantKey": "tenant-A-uuid"})
        assert exc_info.value.code == "INDEX_MISSING_TENANT_PREDICATE"

    def _root_lookup_plan(self, key: dict[str, Any]) -> dict[str, Any]:
        node = self._index_node(collection="Tenant", condition=self._dnf([self._eq("_key", key)]))
        return _wrap_plan([_singleton_node(), node, _return_node(nid=3)])

    def test_a_tenant_key_bind_other_than_the_sessions_is_refused(self) -> None:
        plan = self._root_lookup_plan({"type": "parameter", "name": "tenantKey"})
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={"tenantKey": "tenant-B-uuid"})
        assert exc_info.value.code == "TENANT_BIND_MISMATCH"

    def test_a_resolved_root_key_is_accepted_only_as_the_planned_sentinel(self) -> None:
        """ArangoDB plans ``@tenantKey`` as its value. Layer 5 plans it as a
        per-call sentinel, so the sentinel in the plan is the bind and the
        session's real key, written as a literal, is not."""
        explained: list[dict[str, Any]] = []

        def explain(aql: str, bind_vars: dict[str, Any] | None = None) -> dict[str, Any]:
            binds = dict(bind_vars or {})
            explained.append(binds)
            key = binds.get("tenantKey", "tenant-A-uuid") if "@tenantKey" in aql else "tenant-A-uuid"
            return {"plan": self._root_lookup_plan({"type": "value", "value": key})}

        db = SimpleNamespace(aql=SimpleNamespace(explain=explain))
        kwargs: dict[str, Any] = {
            "db": db,
            "manifest": _manifest(),
            "sharding_profile": _sharding_profile(),
            "session": _FakeSession(),
        }
        validate_plan(
            aql="FOR t IN Tenant FILTER t._key == @tenantKey RETURN t",
            bind_vars={"tenantKey": "tenant-A-uuid"},
            **kwargs,
        )
        sentinel = explained[0]["tenantKey"]
        assert sentinel != "tenant-A-uuid" and sentinel.startswith("__tenant_key_sentinel_")

        with pytest.raises(TenantScopeViolation) as exc_info:
            validate_plan(
                aql="FOR t IN Tenant FILTER t._key == 'tenant-A-uuid' RETURN t", bind_vars={}, **kwargs
            )
        assert exc_info.value.code == "TENANT_ROOT_UNCONSTRAINED"

    @staticmethod
    def _eq(attr: str, rhs: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": "compare ==",
            "subNodes": [
                {
                    "type": "attribute access",
                    "name": attr,
                    "subNodes": [{"type": "reference", "name": "doc", "id": 100}],
                },
                rhs,
            ],
        }

    def _dnf(self, *branches: list[dict[str, Any]]) -> dict[str, Any]:
        """An index condition as ArangoDB gives it: an OR of AND branches."""
        return {"type": "n-ary or", "subNodes": [{"type": "n-ary and", "subNodes": b} for b in branches]}

    def test_every_branch_of_an_index_condition_is_scoped(self) -> None:
        tenant = self._eq("TENANT_HEX_ID", {"type": "parameter", "name": "tenantId"})
        cond = self._dnf(
            [tenant, self._eq("NAME", {"type": "value", "value": "x"})],
            [tenant, self._eq("NAME", {"type": "value", "value": "y"})],
        )
        node = self._index_node(collection="Employee", condition=cond)
        _call_validate(plan=_wrap_plan([_singleton_node(), node, _return_node(nid=3)]))

    @pytest.mark.parametrize(
        ("collection", "attr", "bind", "code"),
        [
            ("Employee", "TENANT_HEX_ID", "tenantId", "INDEX_MISSING_TENANT_PREDICATE"),
            ("Tenant", "_key", "tenantKey", "TENANT_ROOT_UNCONSTRAINED"),
        ],
    )
    def test_a_branch_without_the_tenant_predicate_is_rejected(
        self, collection: str, attr: str, bind: str, code: str
    ) -> None:
        cond = self._dnf(
            [self._eq(attr, {"type": "parameter", "name": bind})],
            [self._eq("NAME", {"type": "value", "value": "x"})],
        )
        node = self._index_node(collection=collection, condition=cond)
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={"tenantId": "tenant-A-uuid", "tenantKey": "tenant-A-uuid"})
        assert exc_info.value.code == code

    def test_a_negated_tenant_predicate_is_rejected(self) -> None:
        tenant = self._eq("TENANT_HEX_ID", {"type": "parameter", "name": "tenantId"})
        cond = self._dnf([{"type": "logical not", "subNodes": [tenant]}])
        node = self._index_node(collection="Employee", condition=cond)
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "INDEX_MISSING_TENANT_PREDICATE"

    def test_an_empty_or_is_rejected(self) -> None:
        node = self._index_node(collection="Employee", condition={"type": "n-ary or", "subNodes": []})
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation):
            _call_validate(plan=plan)

    def test_tenant_root_index_without_tenant_key_rejected(self) -> None:
        node = self._index_node(
            collection="Tenant",
            condition={
                "type": "compare ==",
                "subNodes": [
                    {
                        "type": "attribute access",
                        "name": "NAME",
                        "subNodes": [{"type": "reference", "name": "doc", "id": 100}],
                    },
                    {"type": "value", "value": "Acme"},
                ],
            },
        )
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "TENANT_ROOT_UNCONSTRAINED"


# ---------------------------------------------------------------------------
# TraversalNode tests
# ---------------------------------------------------------------------------


class TestTraversalNode:
    def _traversal(
        self,
        *,
        graph_name: str | None = None,
        vertex_collections: list[str] | None = None,
        prune: Any = None,
    ) -> dict[str, Any]:
        node: dict[str, Any] = {
            "type": "TraversalNode",
            "id": 2,
            "options": {"prune": prune} if prune is not None else {},
        }
        if graph_name is not None:
            node["graphName"] = graph_name
        if vertex_collections is not None:
            node["graph"] = {"vertexCollections": vertex_collections}
        return node

    def test_unconstrained_traversal_rejected(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                self._traversal(vertex_collections=["Employee", "Asset"]),
                _return_node(nid=3),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"

    def test_disjoint_smartgraph_traversal_accepted(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                self._traversal(graph_name="TenantGraph"),
                _return_node(nid=3),
            ]
        )
        _call_validate(plan=plan)

    def test_non_disjoint_smartgraph_traversal_rejected(self) -> None:
        """Non-disjoint named graph with smartgraph vertices and no
        ``prune`` on ``@tenantId`` → rejected. Tenant-scoped vertices
        could leak across tenants in a non-disjoint SmartGraph; only a
        per-step tenant filter or a disjoint SmartGraph proves the
        constraint.
        """
        sharding = _sharding_profile()
        # Add a non-disjoint graph whose vertices include a smartgraph
        # collection — the path that exercises the rejection branch.
        sharding["graphs"].append(
            {
                "name": "SharedSmartGraph",
                "smartGraphAttribute": "TENANT_HEX_ID",
                "isDisjoint": False,
                "vertexCollections": ["Employee"],
            }
        )
        plan = _wrap_plan(
            [
                _singleton_node(),
                self._traversal(graph_name="SharedSmartGraph"),
                _return_node(nid=3),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, sharding_profile=sharding)
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"

    def test_satellite_only_traversal_accepted(self) -> None:
        # A named graph's definition bounds what it reaches: CountryGraph
        # holds only the satellite Country.
        plan = _wrap_plan(
            [
                _singleton_node(),
                self._traversal(graph_name="CountryGraph", vertex_collections=["Country"]),
                _return_node(nid=3),
            ]
        )
        # No bind-var needed — satellite-only.
        _call_validate(
            plan=plan,
            bind_vars={},
            session=_FakeSession(tenant_id=None),
        )

    # The shape a real EXPLAIN gives ``FOR v IN 1..3 OUTBOUND s LINK PRUNE
    # <prune> FILTER <filter>``: the PRUNE in ``expression``, the FILTER
    # fused into ``condition`` as an OR of AND branches, and the vertex
    # collections at the top level. A real plan has the tenant resolved to
    # the per-call sentinel; with no EXPLAIN only ``@tenantId`` counts.

    @staticmethod
    def _field(op: str, value: Any, attr: str = "TENANT_HEX_ID") -> dict[str, Any]:
        return {
            "type": op,
            "subNodes": [
                {"type": "attribute access", "name": attr, "subNodes": [{"type": "reference", "name": "v"}]},
                value,
            ],
        }

    TENANT = {"type": "parameter", "name": "tenantId"}
    OTHER = {"type": "value", "value": "tenant-B-uuid"}

    def _real(self, *, prune: Any = None, condition: Any = None, graph: Any = None) -> dict[str, Any]:
        node: dict[str, Any] = {
            "type": "TraversalNode",
            "id": 2,
            "graph": graph if graph is not None else ["TENANTOWNSASSET"],
            "vertexCollections": ["Asset", "TENANTOWNSASSET"],
            "edgeCollections": ["TENANTOWNSASSET"],
            "vertexOutVariable": {"name": "v", "id": 0},
            "options": {},
        }
        if prune is not None:
            node["expression"] = prune
        if condition is not None:
            node["condition"] = condition
        return node

    @staticmethod
    def _dnf(*branches: list[dict[str, Any]]) -> dict[str, Any]:
        return {"type": "n-ary or", "subNodes": [{"type": "n-ary and", "subNodes": b} for b in branches]}

    def _validate(self, node: dict[str, Any], *extra: dict[str, Any]) -> None:
        _call_validate(
            plan=_wrap_plan([_singleton_node(), node, *extra, _return_node(nid=9)]),
            bind_vars={"tenantId": "tenant-A-uuid"},
        )

    def test_a_traversal_that_prunes_and_filters_on_the_tenant_is_accepted(self) -> None:
        self._validate(
            self._real(
                prune=self._field("compare !=", self.TENANT),
                condition=self._dnf([self._field("compare ==", self.TENANT)]),
            )
        )

    def test_a_tenant_filter_left_as_a_calculation_counts(self) -> None:
        calc = {
            "type": "CalculationNode",
            "id": 3,
            "outVariable": {"name": "6", "id": 6},
            "expression": self._field("compare ==", {"type": "parameter", "name": "tenantId"}),
        }
        filter_node = {"type": "FilterNode", "id": 4, "inVariable": {"name": "6", "id": 6}}
        self._validate(
            self._real(prune=self._field("compare !=", {"type": "parameter", "name": "tenantId"})),
            calc,
            filter_node,
        )

    def test_a_prune_that_stops_at_more_than_other_tenants_is_accepted(self) -> None:
        stops_more = {
            "type": "logical or",
            "subNodes": [
                self._field("compare !=", self.TENANT),
                self._field("compare ==", self.OTHER, "NAME"),
            ],
        }
        self._validate(
            self._real(prune=stops_more, condition=self._dnf([self._field("compare ==", self.TENANT)]))
        )

    @pytest.mark.parametrize(
        ("prune", "condition"),
        [
            # PRUNE alone yields the first vertex of another tenant.
            ("tenant !=", None),
            # FILTER alone walks through other tenants' vertices.
            (None, "tenant =="),
            # A PRUNE that only mentions the tenant.
            ("tenant ==", "tenant =="),
            ("tenant != AND name", "tenant =="),
            ("string", "tenant =="),
            # A filter with a branch that is not the tenant's.
            ("tenant !=", "tenant == OR name"),
            ("tenant !=", "other =="),
        ],
    )
    def test_a_traversal_that_can_reach_or_yield_another_tenant_is_rejected(
        self, prune: str | None, condition: str | None
    ) -> None:
        name = self._field("compare ==", {"type": "value", "value": "x"}, "NAME")
        prunes = {
            "tenant !=": self._field("compare !=", self.TENANT),
            "tenant ==": self._field("compare ==", self.TENANT),
            "tenant != AND name": {
                "type": "logical and",
                "subNodes": [self._field("compare !=", self.TENANT), name],
            },
        }
        conditions = {
            "tenant ==": self._dnf([self._field("compare ==", self.TENANT)]),
            "tenant == OR name": self._dnf([self._field("compare ==", self.TENANT)], [name]),
            "other ==": self._dnf([self._field("compare ==", self.OTHER)]),
        }
        node = self._real(
            prune=prunes.get(prune) if prune else None,
            condition=conditions.get(condition) if condition else None,
        )
        if prune == "string":
            node["options"] = {"prune": "v.TENANT_HEX_ID != @tenantId"}
        with pytest.raises(TenantScopeViolation) as exc_info:
            self._validate(node)
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"

    def test_a_named_disjoint_smartgraph_in_a_real_plan_is_accepted(self) -> None:
        node = self._real(graph="TenantGraph")
        node["vertexCollections"] = ["Tenant", "Employee", "Asset"]
        self._validate(node)

    # ``FOR c IN Country FOR v IN 1..1 OUTBOUND c COUNTRYEDGE``: without a
    # named graph the plan lists only the collections the query names, not
    # where the edges lead, so a traversal from global data (or from a fixed
    # vertex id, when only the edge collection is listed) may reach any
    # tenant's vertices. It needs the tenant guard like any other.

    @pytest.mark.parametrize("listed", [["Country", "COUNTRYEDGE"], ["COUNTRYEDGE"]])
    def test_a_traversal_over_edges_from_global_data_needs_the_guard(self, listed: list[str]) -> None:
        # Before: accepted unguarded; on ArangoDB it returned another
        # tenant's vertices.
        node = self._real(graph=["COUNTRYEDGE"])
        node["vertexCollections"] = listed
        node["edgeCollections"] = ["COUNTRYEDGE"]
        with pytest.raises(TenantScopeViolation) as exc_info:
            self._validate(node)
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"

        guarded = self._real(
            graph=["COUNTRYEDGE"],
            prune=self._field("compare !=", self.TENANT),
            condition=self._dnf([self._field("compare ==", self.TENANT)]),
        )
        guarded["vertexCollections"] = listed
        guarded["edgeCollections"] = ["COUNTRYEDGE"]
        self._validate(guarded)

    # ``FOR v IN 1..1 OUTBOUND t TENANTOWNSASSET`` from the session's tenant
    # document: the tenant root has no tenant field and AQL tests the PRUNE
    # on the start vertex, so the boundary keeps the session's own tenant
    # document inside it, ``CONCAT("Tenant/", @tenantKey)`` by ``_id``.

    @staticmethod
    def _root_id(prefix: str = "Tenant/", key: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "type": "function call",
            "name": "CONCAT",
            "subNodes": [
                {
                    "type": "array",
                    "subNodes": [
                        {"type": "value", "value": prefix},
                        key or {"type": "parameter", "name": "tenantKey"},
                    ],
                }
            ],
        }

    def _root_aware(self, own: dict[str, Any], *, filter_branch: bool = True) -> dict[str, Any]:
        prune = {
            "type": "logical and",
            "subNodes": [self._field("compare !=", self.TENANT), self._field("compare !=", own, "_id")],
        }
        branches = [[self._field("compare ==", self.TENANT)]]
        if filter_branch:
            branches.append([self._field("compare ==", own, "_id")])
        return self._real(prune=prune, condition=self._dnf(*branches))

    def _validate_with_key(self, node: dict[str, Any], *extra: dict[str, Any]) -> None:
        _call_validate(
            plan=_wrap_plan([_singleton_node(), node, *extra, _return_node(nid=9)]),
            bind_vars={"tenantId": "tenant-A-uuid", "tenantKey": "tenant-A-uuid"},
        )

    def test_a_boundary_that_keeps_the_sessions_own_tenant_document_is_accepted(self) -> None:
        self._validate_with_key(self._root_aware(self._root_id()))

    def test_a_tenant_filter_or_the_own_root_left_as_a_calculation_counts(self) -> None:
        node = self._root_aware(self._root_id())
        del node["condition"]
        calc = {
            "type": "CalculationNode",
            "id": 3,
            "outVariable": {"name": "6", "id": 6},
            "expression": {
                "type": "logical or",
                "subNodes": [
                    self._field("compare ==", self.TENANT),
                    self._field("compare ==", self._root_id(), "_id"),
                ],
            },
        }
        filter_node = {"type": "FilterNode", "id": 4, "inVariable": {"name": "6", "id": 6}}
        self._validate_with_key(node, calc, filter_node)

    @pytest.mark.parametrize(
        "own",
        [
            # Another tenant's document, written as a literal.
            {"type": "value", "value": "Tenant/tenant-B-uuid"},
            # The session's own, written as a literal: only the bind counts.
            {"type": "value", "value": "Tenant/tenant-A-uuid"},
            # A document of a collection that is not the tenant root.
            "Employee/",
            # Another tenant's key in the CONCAT.
            "literal key",
        ],
        ids=["literal-other-root", "literal-own-root", "not-a-root-collection", "literal-key"],
    )
    def test_a_boundary_around_any_other_document_is_rejected(self, own: Any) -> None:
        if own == "Employee/":
            own = self._root_id("Employee/")
        elif own == "literal key":
            own = self._root_id(key={"type": "value", "value": "tenant-B-uuid"})
        with pytest.raises(TenantScopeViolation) as exc_info:
            self._validate_with_key(self._root_aware(own))
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"

    def test_a_filter_branch_that_is_neither_the_tenant_nor_its_root_is_rejected(self) -> None:
        name = self._field("compare ==", {"type": "value", "value": "x"}, "NAME")
        node = self._root_aware(self._root_id(), filter_branch=False)
        node["condition"]["subNodes"].append({"type": "n-ary and", "subNodes": [name]})
        with pytest.raises(TenantScopeViolation) as exc_info:
            self._validate_with_key(node)
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"

    def test_a_resolved_own_root_is_accepted_only_as_the_planned_sentinel(self) -> None:
        """ArangoDB folds ``CONCAT("Tenant/", @tenantKey)`` to one value.
        Layer 5 plans ``@tenantKey`` as a per-call sentinel, so only
        ``Tenant/<sentinel>`` is the session's own document; the real key,
        written as a literal, is not."""

        def explain(aql: str, bind_vars: dict[str, Any] | None = None) -> dict[str, Any]:
            binds = dict(bind_vars or {})
            key = binds["tenantKey"] if "@tenantKey" in aql else "tenant-A-uuid"
            tenant = {"type": "value", "value": binds.get("tenantId")}
            own = {"type": "value", "value": f"Tenant/{key}"}
            prune = {
                "type": "logical and",
                "subNodes": [self._field("compare !=", tenant), self._field("compare !=", own, "_id")],
            }
            condition = self._dnf(
                [self._field("compare ==", tenant)], [self._field("compare ==", own, "_id")]
            )
            node = self._real(prune=prune, condition=condition)
            return {"plan": _wrap_plan([_singleton_node(), node, _return_node(nid=9)])}

        kwargs: dict[str, Any] = {
            "db": SimpleNamespace(aql=SimpleNamespace(explain=explain)),
            "manifest": _manifest(),
            "sharding_profile": _sharding_profile(),
            "session": _FakeSession(),
        }
        binds = {"tenantId": "tenant-A-uuid", "tenantKey": "tenant-A-uuid"}
        validate_plan(aql='... CONCAT("Tenant/", @tenantKey) ...', bind_vars=binds, **kwargs)
        with pytest.raises(TenantScopeViolation) as exc_info:
            validate_plan(
                aql="... 'Tenant/tenant-A-uuid' ...", bind_vars={"tenantId": "tenant-A-uuid"}, **kwargs
            )
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"


# ---------------------------------------------------------------------------
# SubqueryNode tests
# ---------------------------------------------------------------------------


class TestSubqueryNode:
    def test_unconstrained_inner_scan_rejected(self) -> None:
        inner = _wrap_plan([_enum_node(nid=10, collection="Employee"), _return_node(nid=11)])
        outer = _wrap_plan(
            [
                _singleton_node(),
                {"type": "SubqueryNode", "id": 2, "subquery": inner},
                _return_node(nid=3),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=outer)
        assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"

    def test_constrained_inner_scan_accepted(self) -> None:
        inner = _wrap_plan(
            [
                _enum_node(nid=10, collection="Employee"),
                _calc_eq_attr_bindvar(
                    nid=11,
                    var_name="doc",
                    attr="TENANT_HEX_ID",
                    bindvar="tenantId",
                ),
                _filter_node(nid=12, calc_id=11),
                _return_node(nid=13),
            ]
        )
        outer = _wrap_plan(
            [
                _singleton_node(),
                {"type": "SubqueryNode", "id": 2, "subquery": inner},
                _return_node(nid=3),
            ]
        )
        _call_validate(plan=outer)


# ---------------------------------------------------------------------------
# Audit logging
# ---------------------------------------------------------------------------


class TestAuditLogging:
    def test_pass_emits_tenant_scope_ok_with_digests(self, caplog: pytest.LogCaptureFixture) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Employee"),
                _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="TENANT_HEX_ID", bindvar="tenantId"),
                _filter_node(nid=4, calc_id=3),
                _return_node(nid=5),
            ]
        )
        with caplog.at_level(logging.INFO, logger="arango_cypher.tenant_plan_validator"):
            _call_validate(plan=plan)
        ok_lines = [r.getMessage() for r in caplog.records if "TENANT_SCOPE_OK" in r.getMessage()]
        assert ok_lines, f"expected one TENANT_SCOPE_OK record; got {caplog.records!r}"
        line = ok_lines[-1]
        assert "tenant=tenant-A-uuid" in line
        assert "aql_digest=" in line
        assert "plan_digest=" in line

    def test_violation_emits_structured_warning_with_digests(self, caplog: pytest.LogCaptureFixture) -> None:
        plan = _wrap_plan([_singleton_node(), _enum_node(nid=2, collection="Employee"), _return_node(nid=3)])
        with caplog.at_level(logging.WARNING, logger="arango_cypher.tenant_plan_validator"):
            with pytest.raises(TenantScopeViolation):
                _call_validate(plan=plan)
        warn_lines = [r.getMessage() for r in caplog.records if "TENANT_SCOPE_VIOLATION" in r.getMessage()]
        assert warn_lines, f"expected violation record; got {caplog.records!r}"
        line = warn_lines[-1]
        assert "code=UNCONSTRAINED_COLLECTION_SCAN" in line
        assert "aql_digest=" in line
        assert "plan_digest=" in line


# ---------------------------------------------------------------------------
# EXPLAIN round-trip (db.aql.explain integration boundary)
# ---------------------------------------------------------------------------


class TestExplainIntegration:
    """When no ``plan_override`` is supplied the validator must call
    ``db.aql.explain``. We mock the DB to confirm the call shape and to
    surface any EXPLAIN failure as a ``TenantScopeViolation`` with code
    ``EXPLAIN_FAILED`` (fail-closed).
    """

    def test_calls_db_explain_and_uses_plan(self) -> None:
        class _FakeAql:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, Any]]] = []

            def explain(self, aql: str, bind_vars: dict[str, Any]) -> dict[str, Any]:
                self.calls.append((aql, dict(bind_vars)))
                return {
                    "plan": _wrap_plan(
                        [_singleton_node(), _enum_node(nid=2, collection="Country"), _return_node(nid=3)]
                    ),
                    "warnings": [],
                }

        class _FakeDb:
            def __init__(self) -> None:
                self.aql = _FakeAql()

        db = _FakeDb()
        validate_plan(
            db=db,
            aql="FOR c IN Country RETURN c",
            bind_vars={},
            manifest=_manifest(),
            sharding_profile=_sharding_profile(),
            session=_FakeSession(tenant_id=None),
        )
        assert db.aql.calls == [("FOR c IN Country RETURN c", {})]

    def test_explain_failure_surfaces_as_violation(self) -> None:
        class _FakeAql:
            def explain(self, aql: str, bind_vars: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("boom")

        class _FakeDb:
            def __init__(self) -> None:
                self.aql = _FakeAql()

        with pytest.raises(TenantScopeViolation) as exc_info:
            validate_plan(
                db=_FakeDb(),
                aql="FOR e IN Employee RETURN e",
                bind_vars={"tenantId": "tenant-A-uuid"},
                manifest=_manifest(),
                sharding_profile=_sharding_profile(),
                session=_FakeSession(),
            )
        assert exc_info.value.code == "EXPLAIN_FAILED"


# ---------------------------------------------------------------------------
# Non-tenant / single-tenant schema short-circuit (regression: Layer 5 used to
# falsely refuse ALL edge access and traversals on schemas with no tenant
# scoping, because edge collections have no conceptual entity — and thus no
# GLOBAL role to short-circuit on — and _check_traversal had no global gate at
# all. Verified live against FinReflectKG, whose manifest has zero scoped
# entities yet every traversal was rejected with UNCONSTRAINED_TRAVERSAL.)
# ---------------------------------------------------------------------------


def _global_only_manifest() -> TenantScopeManifest:
    """A schema with no tenant model: every conceptual entity is GLOBAL and
    there is no tenant root. Edge collections (e.g. ``relations``) are not
    mapped to any entity, so their role resolves to ``None``.
    """
    return TenantScopeManifest(
        tenant_entity=None,
        entities={
            "ORG": EntityScope(role=EntityTenantRole.GLOBAL, denorm_field=None, reachable_from_tenant=False),
            "PERSON": EntityScope(
                role=EntityTenantRole.GLOBAL, denorm_field=None, reachable_from_tenant=False
            ),
        },
    )


class TestNonTenantSchemaShortCircuit:
    """On a schema with no tenant scoping, Layer 5 must execute (nothing to
    isolate) instead of refusing. No sharding profile, no tenant bind."""

    _unbound = _FakeSession(tenant_id=None, tenant_key=None)

    def test_node_scan_on_global_collection_accepted(self) -> None:
        plan = _wrap_plan([_singleton_node(), _enum_node(nid=2, collection="Node"), _return_node(nid=3)])
        _call_validate(
            plan=plan,
            bind_vars={},
            manifest=_global_only_manifest(),
            sharding_profile={},
            collection_to_entity={"Node": "ORG"},
            session=self._unbound,
        )

    def test_edge_collection_scan_accepted(self) -> None:
        # ``relations`` maps to no entity (role None) and has unknown layout
        # — previously this fell through to UNCONSTRAINED_COLLECTION_SCAN.
        plan = _wrap_plan([_singleton_node(), _enum_node(nid=2, collection="relations"), _return_node(nid=3)])
        _call_validate(
            plan=plan,
            bind_vars={},
            manifest=_global_only_manifest(),
            sharding_profile={},
            collection_to_entity={"Node": "ORG"},
            session=self._unbound,
        )

    def test_edge_index_lookup_accepted(self) -> None:
        node = {
            "type": "IndexNode",
            "id": 2,
            "collection": "relations",
            "outVariable": {"name": "e", "id": 100},
            "condition": None,
        }
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        _call_validate(
            plan=plan,
            bind_vars={},
            manifest=_global_only_manifest(),
            sharding_profile={},
            collection_to_entity={"Node": "ORG"},
            session=self._unbound,
        )

    def test_anonymous_traversal_accepted(self) -> None:
        # Real anonymous-traversal shape: top-level vertex/edge collection
        # lists, and ``graph`` is a *list* of edge collections (not a dict).
        node = {
            "type": "TraversalNode",
            "id": 2,
            "options": {},
            "graph": ["relations"],
            "vertexCollections": ["Node", "relations"],
            "edgeCollections": ["relations"],
        }
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        _call_validate(
            plan=plan,
            bind_vars={},
            manifest=_global_only_manifest(),
            sharding_profile={},
            collection_to_entity={"Node": "ORG"},
            session=self._unbound,
        )

    def test_tenant_scoped_traversal_still_refused(self) -> None:
        # DEFENCE IN DEPTH: the short-circuit must NOT weaken enforcement.
        # The same anonymous-traversal shape touching a TENANT_SCOPED
        # collection (Employee, smartgraph) is still refused.
        node = {
            "type": "TraversalNode",
            "id": 2,
            "options": {},
            "graph": ["TENANTOWNSEMPLOYEE"],
            "vertexCollections": ["Tenant", "Employee"],
            "edgeCollections": ["TENANTOWNSEMPLOYEE"],
        }
        plan = _wrap_plan([_singleton_node(), node, _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)  # default _manifest() + _sharding_profile()
        assert exc_info.value.code == "UNCONSTRAINED_TRAVERSAL"

    def test_tenant_scoped_edge_scan_still_refused(self) -> None:
        # Employee (TENANT_SCOPED, smartgraph) scanned without a tenant
        # predicate is still refused — the gate only spares non-touching
        # collections.
        plan = _wrap_plan([_singleton_node(), _enum_node(nid=2, collection="Employee"), _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={})
        assert exc_info.value.code == "UNCONSTRAINED_COLLECTION_SCAN"


# ---------------------------------------------------------------------------
# No manifest: fail closed
# ---------------------------------------------------------------------------


class TestNoManifestFailsClosed:
    """``validate_plan`` accepts ``manifest=None`` in its signature; the walker
    dereferenced it unconditionally, so a direct call crashed with
    AttributeError mid-check instead of refusing. Found by mypy."""

    def test_a_missing_manifest_is_a_refusal_not_a_crash(self) -> None:
        with pytest.raises(TenantScopeViolation) as exc_info:
            validate_plan(
                db=None,
                aql="FOR c IN Country RETURN c",
                bind_vars={},
                manifest=None,
                sharding_profile=None,
                session=_FakeSession(),
                plan_override=_wrap_plan([_singleton_node(), _return_node(nid=2)]),
            )

        assert exc_info.value.code == "NO_TENANT_MANIFEST"


# ---------------------------------------------------------------------------
# Function calls that read data by document id, collection name or job id
# ---------------------------------------------------------------------------


def _document_call(name: str = "DOCUMENT", *, kind: str = "function call") -> dict[str, Any]:
    return {
        "type": kind,
        "name": name,
        "subNodes": [{"type": "array", "subNodes": [{"type": "value", "value": "Asset/b1"}]}],
    }


def _calc_of(expression: dict[str, Any], *, nid: int = 2) -> dict[str, Any]:
    return {
        "type": "CalculationNode",
        "id": nid,
        "expression": expression,
        "outVariable": {"id": 9, "name": "d"},
    }


class TestDocumentReads:
    """``RETURN DOCUMENT('Asset/b1')`` has no collection access in its plan,
    only a CalculationNode, and reads whichever document it names; so does
    ``RETURN LENGTH(Asset)``, which the plan gives as ``COLLECTION_COUNT``
    and which counts the whole collection."""

    @pytest.mark.parametrize(
        ("expression", "code"),
        [
            (_document_call(), "DOCUMENT_CALL"),
            (_document_call("COLLECTION_COUNT"), "COLLECTION_COUNT_CALL"),
            (_document_call("COLLECTIONS"), "COLLECTION_LIST_CALL"),
            (_document_call("PREGEL_RESULT"), "PREGEL_RESULT_CALL"),
            (_document_call("CALL"), "DYNAMIC_FUNCTION_CALL"),
            (_document_call("APPLY"), "DYNAMIC_FUNCTION_CALL"),
            (_document_call("T::GET", kind="user function call"), "USER_FUNCTION_CALL"),
        ],
    )
    def test_a_document_read_is_refused(self, expression: dict[str, Any], code: str) -> None:
        plan = _wrap_plan([_singleton_node(), _calc_of(expression), _return_node(nid=3)])
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={})
        assert exc_info.value.code == code
        assert exc_info.value.aql_digest and exc_info.value.plan_digest

    def test_a_document_read_inside_a_subquery_is_refused(self) -> None:
        inner = [_singleton_node(), _calc_of(_document_call(), nid=11), _return_node(nid=12)]
        plan = _wrap_plan(
            [
                _singleton_node(),
                {"type": "SubqueryNode", "id": 2, "subquery": {"nodes": inner}},
                _return_node(nid=3),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan, bind_vars={})
        assert exc_info.value.code == "DOCUMENT_CALL"

    def test_a_document_read_beside_a_scoped_scan_is_refused(self) -> None:
        plan = _wrap_plan(
            [
                _singleton_node(),
                _enum_node(nid=2, collection="Employee"),
                _calc_eq_attr_bindvar(nid=3, var_name="doc", attr="TENANT_HEX_ID", bindvar="tenantId"),
                _filter_node(nid=4, calc_id=3),
                _calc_of(_document_call(), nid=5),
                _return_node(nid=6),
            ]
        )
        with pytest.raises(TenantScopeViolation) as exc_info:
            _call_validate(plan=plan)
        assert exc_info.value.code == "DOCUMENT_CALL"

    def test_a_schema_without_tenant_data_allows_it(self) -> None:
        plan = _wrap_plan([_singleton_node(), _calc_of(_document_call()), _return_node(nid=3)])
        _call_validate(
            plan=plan,
            bind_vars={},
            manifest=_global_only_manifest(),
            sharding_profile={},
            collection_to_entity={"Node": "ORG"},
            session=_FakeSession(tenant_id=None, tenant_key=None),
        )

    def test_an_admin_bypass_allows_it(self) -> None:
        plan = _wrap_plan([_singleton_node(), _calc_of(_document_call()), _return_node(nid=3)])
        validate_plan(
            db=None,
            aql="RETURN DOCUMENT('Asset/b1')",
            bind_vars={},
            manifest=_manifest(),
            sharding_profile=_sharding_profile(),
            session=_FakeSession(is_admin=True),
            plan_override=plan,
            admin_bypass=True,
            bypass_reason="INCIDENT-42 cross-tenant audit",
        )

    def test_other_functions_are_allowed(self) -> None:
        plan = _wrap_plan([_singleton_node(), _calc_of(_document_call("UPPER")), _return_node(nid=3)])
        _call_validate(plan=plan, bind_vars={})
