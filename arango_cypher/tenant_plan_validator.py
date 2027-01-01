"""Layer 5 — EXPLAIN-plan tenant-scope validator (the security boundary).

This module implements the safety boundary defined by
``docs/multitenant_prd.md`` §1.2 / §8 and ``docs/agent_prompts_multitenant.md``
Wave 7 part 3:

  A query is *safe* if, for every collection it reads, one of these
  holds:
    1. The collection's physical layout kind is ``satellite``.
    2. The collection's physical layout kind is ``smartgraph`` AND the
       plan's access node carries a bind-var-based filter / index
       predicate of the form ``doc.<smartGraphAttribute> == @tenantId``
       whose ``@tenantId`` value equals the session's tenant id.
    3. The collection is ``Tenant`` (TENANT_ROOT) AND the access is
       keyed by ``@tenantKey`` (the session tenant's ``_key``).
    4. The access occurs inside a subquery or traversal whose
       enclosing constraint already guarantees the per-document
       tenant id matches ``@tenantId``.

``validate_plan`` calls ArangoDB ``EXPLAIN`` once per query and walks
the resulting plan, refusing anything that does not satisfy the above
**regardless of which upstream layer produced the AQL**. It trusts no
LLM, no guardrail, no AST pass, no transpiler — if Layer 5 passes, the
query is safe; if it refuses, the query does not execute.

This is the security boundary. Every refusal emits a structured
``TENANT_SCOPE_VIOLATION`` audit log line with both the AQL and plan
digests; every pass emits a ``TENANT_SCOPE_OK`` line with the same
digests. Both are required for audit replay — do not silence the OK
line for performance.

Wired through :func:`arango_query_core.exec.safe_execute` (Wave 7
part 4), which spreads ``{tenantId, tenantKey}`` from the session
over the client-supplied bind vars **last** so the session value
silently wins.

Layer 5 is independent of Wave 8a's Layers 3 / 4 (AST rewrites). The
predicates Layer 3 / 4 inject (``doc.<field> == @tenantId``) are the
shapes Layer 5 recognises here.

Bind-resolution sentinel (real-ArangoDB EXPLAIN)
------------------------------------------------
ArangoDB's EXPLAIN **resolves value bind parameters into literal
``value`` nodes** in the returned plan — a ``@tenantId`` reference
becomes ``{"type": "value", "value": "<the tenant id>"}``, and the
optimiser frequently fuses the injected ``FILTER`` *into* the
``EnumerateCollectionNode`` (``node["filter"]``) rather than leaving a
standalone ``CalculationNode``. A naïve "only accept a ``parameter``
node named tenantId" check therefore fails on every real query, while
a "accept any literal on the tenant field" check would re-open the T2
literal-smuggling hole (a caller could hard-code another tenant's id).

To get both safety and real-DB compatibility, :func:`validate_plan`
EXPLAINs with a fresh, unguessable **sentinel** substituted for
``tenantId`` (``bind_vars`` for execution are untouched). The plan
walker then accepts a tenant-field equality only when it compares
against (a) a ``parameter`` named ``tenantId`` — the hand-crafted /
``plan_override`` shape used by tests and any ArangoDB build that does
not fold the bind — or (b) a ``value`` literal **equal to the
per-call sentinel**. Because the sentinel is random per validation, a
caller cannot smuggle a matching literal, so a literal that is *not*
the sentinel is still refused as ``LITERAL_TENANT_PREDICATE``. The
walker also descends through ``AND`` conjunctions (never ``OR``) and
inspects the inline ``EnumerateCollectionNode.filter`` so a fused
predicate is recognised.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .nl2cypher.tenant_scope import EntityTenantRole, TenantScopeManifest
from .tenant_plan_cache import (
    PLAN_CACHE,
    CachedCertification,
    plan_cache_key,
    plan_cache_stats,
    reset_plan_cache,
)
from .tenant_plan_collections import (
    collection_layout_kind,
    collection_role,
    collection_tenant_field,
    collection_touches_tenant,
    schema_collections,
    schema_touches_tenant,
    tenant_root_collections,
    traversal_graph_name,
    traversal_reachable_vertex_collections,
    traversal_tenant_fields,
)
from .tenant_plan_functions import find_refused_call
from .tenant_plan_nodes import find_service_collection, find_unchecked_node, join_members
from .tenant_plan_projections import resolve_loaded_attributes

logger = logging.getLogger(__name__)

# MT-7 — dedicated admin cross-tenant bypass audit stream. Kept separate
# from the module logger (which carries the routine TENANT_SCOPE_OK /
# TENANT_SCOPE_VIOLATION lines) so operators can route, retain, and alert
# on privilege-escalation events independently (PRD §10: "Log every
# request to a separate audit stream with the bypass reason").
audit_logger = logging.getLogger("arango_cypher.tenant_audit")


# ---------------------------------------------------------------------------
# Public exceptions
# ---------------------------------------------------------------------------


class TenantScopeViolation(Exception):
    """Layer 5 refused the query as unsafe.

    Carries machine-actionable diagnostic fields:

    * ``code`` — short reason code (e.g. ``UNCONSTRAINED_COLLECTION_SCAN``,
      ``LITERAL_TENANT_PREDICATE``, ``TENANT_BIND_MISMATCH``). Used for
      log aggregation and red-team-corpus assertions.
    * ``message`` — human-readable description of the violation.
    * ``aql_digest`` — sha256 of the AQL plus its sorted bind vars; lets
      auditors replay the exact submission without storing the raw text.
    * ``plan_digest`` — sha256 of the EXPLAIN plan as JSON with
      ``sort_keys=True``; lets auditors recover the exact refused plan
      shape.
    """

    def __init__(
        self,
        *,
        code: str,
        message: str,
        aql_digest: str = "",
        plan_digest: str = "",
    ):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.aql_digest = aql_digest
        self.plan_digest = plan_digest


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def validate_plan(
    *,
    db: Any,
    aql: str,
    bind_vars: dict[str, Any],
    manifest: TenantScopeManifest | None,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str] | None = None,
    session: Any,
    plan_override: dict[str, Any] | None = None,
    admin_bypass: bool = False,
    bypass_reason: str = "",
) -> None:
    """Refuse the query if its EXPLAIN plan violates §1.2.

    MT-7 — admin cross-tenant bypass. When ``admin_bypass`` is set AND
    the session is flagged ``is_admin`` AND a non-empty ``bypass_reason``
    is supplied, the tenant-scope enforcement (the bind-var identity gate
    and the per-node tenant-predicate walk) is skipped so an operator may
    legitimately span tenants (PRD §10). The **structural** checks are
    NOT bypassed — the query is still EXPLAINed and a failed / malformed
    plan is still refused. Every honoured bypass emits an
    ``ADMIN_CROSS_TENANT_BYPASS`` line to the dedicated
    ``arango_cypher.tenant_audit`` stream with the reason and digests. A
    bypass requested without admin rights or without a reason is ignored
    (falls through to normal enforcement) — defence in depth behind the
    route's own gate. The plan-shape cache is skipped for bypass calls
    (they never run the structural walk, so must not populate or read the
    certification LRU).

    Algorithm (PRD §8.2):

    1. Fetch ``plan = db.aql.explain(aql, bind_vars=bind_vars)["plan"]``.
       (When ``plan_override`` is supplied — used by unit tests — skip
       the round-trip and use it directly. The override path is only
       activated when explicitly passed; it never substitutes for a
       missing ``db`` in production.)
    2. Walk the plan nodes and classify each into ``satellite``,
       ``tenant_root`` (Tenant collection), ``tenant_scoped``, or
       ``unknown``. If any node is ``tenant_scoped`` (i.e. the plan
       reads a smartgraph collection or a manifest-tagged
       ``TENANT_SCOPED`` entity), the query is *tenant-touching* and
       the bind-var sanity check must pass:

       * ``session.tenant_id`` must not be ``None``.
       * **If** ``bind_vars`` carries a ``tenantId``, it must equal
         ``session.tenant_id``. When ``tenantId`` is absent (the AQL
         never references ``@tenantId`` — e.g. an unconstrained scan, or
         a storage-isolated disjoint-smartgraph traversal) the precise
         per-node walk below decides: it refuses an unconstrained scan
         with ``UNCONSTRAINED_COLLECTION_SCAN`` and accepts a disjoint
         smartgraph. Layer 6 (``safe_execute``) only injects the
         ``@tenantId`` bind when the query references it, so ``tenantId``
         being present here already implies it equals the session value
         — the equality check is retained as defence in depth.

       If the plan touches **only** satellite / global / Tenant-by-key
       collections, the bind-var check is **not** required — pure
       reference-data queries (e.g. ``FOR c IN Country RETURN c``)
       remain executable without a tenant binding.

    3. Per node type, refuse anything not covered by §1.2 (see helpers
       below).

    4. Emit a structured audit log line (pass *and* refuse).

    Raises :class:`TenantScopeViolation` on refusal.
    """
    # Bind-resolution sentinel: real ArangoDB EXPLAIN folds the
    # ``@tenantId`` value bind into literal ``value`` nodes, so we
    # cannot tell a session-injected ``@tenantId`` from a caller-
    # smuggled literal by node *type* alone. We EXPLAIN with a fresh
    # unguessable sentinel substituted for ``tenantId`` (execution
    # bind_vars are NOT touched — Layer 6 executes with the real
    # value); the walker then accepts a tenant-field equality against
    # the sentinel as proof the predicate is the resolved session
    # bind, and refuses any *other* literal. ``plan_override`` callers
    # (unit tests) skip EXPLAIN entirely and so have no sentinel — the
    # walker falls back to accepting only ``parameter``-typed
    # ``@tenantId`` nodes, exactly as before.
    # MT-7 — is the caller an authorised cross-tenant admin? Honoured
    # only for a session flagged is_admin with a non-empty reason; an
    # unauthorised bypass request falls through to normal enforcement.
    bypass_active = bool(admin_bypass) and bool(getattr(session, "is_admin", False)) and bool(bypass_reason)

    # MT-6 — plan-shape cache. When the same (aql, binds, schema) shape has
    # already been certified we skip the EXPLAIN + structural walk, but
    # still run the per-call bind-var gate and emit the audit line. The
    # cache is only consulted on the real-EXPLAIN path; ``plan_override``
    # (unit tests) always walks the supplied plan so tests stay
    # deterministic and never populate the cache. Bypass calls skip the
    # cache entirely — they don't run the structural walk, so a cached
    # verdict is neither produced nor consulted for them.
    cache_key: str | None = None
    if plan_override is None and not bypass_active and manifest is not None:
        cache_key = plan_cache_key(aql, bind_vars, manifest, sharding_profile, collection_to_entity)
        cached = PLAN_CACHE.get(cache_key) if cache_key is not None else None
        if cached is not None:
            digests = _digests(aql=aql, bind_vars=bind_vars, plan=None)
            digests["plan_digest"] = cached.plan_digest
            _enforce_tenant_bindvars(
                touches_tenant_data=cached.touches_tenant_data,
                bind_vars=bind_vars,
                session=session,
                digests=digests,
            )
            _log_pass(session=session, cached=True, **digests)
            return

    tenant_sentinel: str | None = None
    tenant_key_sentinel: str | None = None
    if plan_override is not None:
        plan = plan_override
    else:
        # ArangoDB resolves bind values in the plan it returns, so the
        # session's binds are planned as per-call sentinels: a sentinel in
        # the plan is the bind, any other literal is the caller's.
        explain_bind_vars = dict(bind_vars or {})
        if "tenantId" in explain_bind_vars:
            tenant_sentinel = f"__tenant_sentinel_{uuid4().hex}__"
            explain_bind_vars["tenantId"] = tenant_sentinel
        if "tenantKey" in explain_bind_vars:
            tenant_key_sentinel = f"__tenant_key_sentinel_{uuid4().hex}__"
            explain_bind_vars["tenantKey"] = tenant_key_sentinel
        try:
            result = db.aql.explain(aql, bind_vars=explain_bind_vars)
        except Exception as exc:
            digests = _digests(aql=aql, bind_vars=bind_vars, plan=None)
            violation = TenantScopeViolation(
                code="EXPLAIN_FAILED",
                message=f"EXPLAIN failed: {type(exc).__name__}: {exc}",
                **digests,
            )
            _log_violation(violation, session=session)
            raise violation from exc
        plan = _coerce_plan(result)

    if not isinstance(plan, dict):
        digests = _digests(aql=aql, bind_vars=bind_vars, plan=None)
        violation = TenantScopeViolation(
            code="EXPLAIN_MALFORMED",
            message=f"EXPLAIN returned non-dict plan: {type(plan).__name__}",
            **digests,
        )
        _log_violation(violation, session=session)
        raise violation

    # MT-7 — authorised admin cross-tenant bypass. The plan is structurally
    # sound (it EXPLAINed and coerced to a dict); skip the tenant-scope
    # enforcement and record the privilege-escalation event on the audit
    # stream. Reached only for is_admin sessions with a reason.
    if bypass_active:
        digests = _digests(aql=aql, bind_vars=bind_vars, plan=plan)
        _log_admin_bypass(session=session, reason=bypass_reason, **digests)
        return

    if manifest is None:
        # Every current caller refuses before reaching here without a
        # manifest, but this is a public security entry point: without one
        # there is nothing to enforce against, so fail closed with a
        # violation — never an AttributeError from inside the walk.
        digests = _digests(aql=aql, bind_vars=bind_vars, plan=plan)
        violation = TenantScopeViolation(
            code="NO_TENANT_MANIFEST",
            message="no tenant-scope manifest to validate against; refusing",
            **digests,
        )
        _log_violation(violation, session=session)
        raise violation

    # The audit log digests the plan as ArangoDB gave it; the checks read the
    # one with 3.12's loaded attributes written as attribute accesses.
    digests = _digests(aql=aql, bind_vars=bind_vars, plan=plan)
    plan = resolve_loaded_attributes(plan)
    raw_nodes = plan.get("nodes")
    nodes: list[dict[str, Any]] = raw_nodes if isinstance(raw_nodes, list) else []

    walker = _PlanWalker(
        plan=plan,
        bind_vars=bind_vars,
        manifest=manifest,
        sharding_profile=sharding_profile or {},
        collection_to_entity=collection_to_entity or {},
        tenant_sentinel=tenant_sentinel,
        tenant_key_sentinel=tenant_key_sentinel,
    )
    touches_tenant_data = walker.classify_touches_tenant_data(nodes)

    # DOCUMENT(), CALL(), APPLY() and user functions read by id, unseen by the walk.
    if schema_touches_tenant(manifest, sharding_profile, collection_to_entity or {}):
        refused = find_refused_call(nodes)
        if refused is not None:
            violation = TenantScopeViolation(code=refused.code, message=refused.message, **digests)
            _log_violation(violation, session=session)
            raise violation
        # Writes, path searches, views: nodes the walk below does not check.
        unchecked = find_unchecked_node(nodes)
        if unchecked is not None:
            violation = TenantScopeViolation(code=unchecked.code, message=unchecked.message, **digests)
            _log_violation(violation, session=session)
            raise violation
        # The service's schema cache and mined examples: no tenant field, all tenants' data.
        service_access = find_service_collection(plan, nodes)
        if service_access is not None:
            violation = TenantScopeViolation(
                code=service_access.code, message=service_access.message, **digests
            )
            _log_violation(violation, session=session)
            raise violation

    _enforce_tenant_bindvars(
        touches_tenant_data=touches_tenant_data,
        bind_vars=bind_vars,
        session=session,
        digests=digests,
    )

    walker.walk(nodes, digests=digests, session=session)

    # Certification succeeded — memoise the structural verdict for this
    # (aql, binds, schema) shape so future calls skip the EXPLAIN + walk. Only
    # reached on the real-EXPLAIN path (``cache_key`` is ``None`` for
    # ``plan_override`` callers and for binds that are not JSON).
    if cache_key is not None:
        PLAN_CACHE.put(
            cache_key,
            CachedCertification(
                touches_tenant_data=touches_tenant_data,
                plan_digest=digests["plan_digest"],
            ),
        )

    _log_pass(
        session=session,
        aql_digest=digests["aql_digest"],
        plan_digest=digests["plan_digest"],
    )


def _enforce_tenant_bindvars(
    *,
    touches_tenant_data: bool,
    bind_vars: dict[str, Any],
    session: Any,
    digests: dict[str, str],
) -> None:
    """Per-call tenant-identity gate (runs on every validate, incl. cache hits).

    Refuses a tenant-touching query when the session has no bound tenant
    (``NO_SESSION_TENANT``) or when a *present* ``@tenantId`` bind
    disagrees with the session tenant (``TENANT_BIND_MISMATCH``). An
    absent ``@tenantId`` bind is not a mismatch — the per-node walk (or
    the cached structural verdict) is what decides those shapes. This is
    intentionally independent of the plan so it stays correct behind the
    MT-6 plan-shape cache, which skips the walk but never this gate.
    """
    if not touches_tenant_data:
        return
    session_tenant = getattr(session, "tenant_id", None)
    if session_tenant is None:
        violation = TenantScopeViolation(
            code="NO_SESSION_TENANT",
            message=("session has no tenant_id; cannot validate tenant-scoped query under tenant-user mode"),
            **digests,
        )
        _log_violation(violation, session=session)
        raise violation

    if "tenantId" in bind_vars and bind_vars["tenantId"] != session_tenant:
        bv_tenant = bind_vars["tenantId"]
        violation = TenantScopeViolation(
            code="TENANT_BIND_MISMATCH",
            message=(
                f"bind_vars['tenantId']={bv_tenant!r} does not match session.tenant_id={session_tenant!r}"
            ),
            **digests,
        )
        _log_violation(violation, session=session)
        raise violation

    # A tenant-root lookup is certified as keyed by @tenantKey, so the key
    # it runs with must be the session's.
    session_key = getattr(session, "tenant_key", None)
    if "tenantKey" in bind_vars and bind_vars["tenantKey"] != session_key:
        bv_key = bind_vars["tenantKey"]
        violation = TenantScopeViolation(
            code="TENANT_BIND_MISMATCH",
            message=f"bind_vars['tenantKey']={bv_key!r} does not match session.tenant_key={session_key!r}",
            **digests,
        )
        _log_violation(violation, session=session)
        raise violation


# ---------------------------------------------------------------------------
# Plan walker (the heart of Layer 5)
# ---------------------------------------------------------------------------


@dataclass
class _PlanWalker:
    plan: dict[str, Any]
    bind_vars: dict[str, Any]
    manifest: TenantScopeManifest
    sharding_profile: dict[str, Any]
    collection_to_entity: dict[str, str]
    # Per-call random sentinel substituted for ``tenantId`` at EXPLAIN
    # time so a resolved bind literal can be told apart from a smuggled
    # one. ``None`` on the ``plan_override`` path (no EXPLAIN ran) — the
    # matchers then accept only ``parameter``-typed ``@tenantId`` nodes.
    tenant_sentinel: str | None = None
    # The same for ``tenantKey``, which keys a tenant-root lookup.
    tenant_key_sentinel: str | None = None

    _nodes: list[Any] = field(default_factory=list)
    _nodes_by_id: dict[Any, dict[str, Any]] = field(default_factory=dict)
    _calc_by_outvar: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        nodes = self.plan.get("nodes") or []
        if isinstance(nodes, list):
            self._nodes = nodes
            for n in nodes:
                if not isinstance(n, dict):
                    continue
                nid = n.get("id")
                if nid is not None:
                    self._nodes_by_id[nid] = n
                if n.get("type") == "CalculationNode":
                    outvar = _outvar_name(n)
                    if outvar:
                        self._calc_by_outvar[outvar] = n

    # ---- Layout / role lookups ---------------------------------------------

    def _layout_kind(self, collection: str) -> str:
        return collection_layout_kind(collection, self.sharding_profile)

    def _tenant_field_for(self, collection: str) -> str | None:
        return collection_tenant_field(
            collection, self.manifest, self.sharding_profile, self.collection_to_entity
        )

    def _is_disjoint_smartgraph(self, graph_name: str) -> bool:
        for g in self.sharding_profile.get("graphs") or []:
            if not isinstance(g, dict):
                continue
            if g.get("name") == graph_name and bool(g.get("isDisjoint")):
                return True
        return False

    def _role_of_collection(self, collection: str) -> EntityTenantRole | None:
        return collection_role(collection, self.manifest, self.collection_to_entity)

    def _is_tenant_touching_collection(self, collection: str) -> bool:
        return collection_touches_tenant(
            collection, self.manifest, self.sharding_profile, self.collection_to_entity
        )

    def _reachable_vertex_collections(self, node: dict[str, Any]) -> list[str]:
        return traversal_reachable_vertex_collections(
            node, self.sharding_profile, self.manifest, self.collection_to_entity
        )

    # ---- Classification pre-pass ------------------------------------------

    def classify_touches_tenant_data(self, nodes: list[dict[str, Any]]) -> bool:
        """Return True iff ANY node accesses a tenant-touching collection.

        Drives the bind-var sanity check in :func:`validate_plan`.
        Walks subquery bodies too so the check is plan-wide.
        """
        for node in nodes:
            if not isinstance(node, dict):
                continue
            t = node.get("type")
            if t in {"EnumerateCollectionNode", "IndexNode"}:
                coll = node.get("collection")
                if isinstance(coll, str) and self._is_tenant_touching_collection(coll):
                    return True
            elif t == "TraversalNode":
                for coll in self._reachable_vertex_collections(node):
                    if self._is_tenant_touching_collection(coll):
                        return True
            elif t == "JoinNode":
                for member in join_members(node) or []:
                    if self._is_tenant_touching_collection(member["collection"]):
                        return True
            elif t == "SubqueryNode":
                sub_nodes = ((node.get("subquery") or {}).get("nodes")) or []
                if isinstance(sub_nodes, list) and self.classify_touches_tenant_data(sub_nodes):
                    return True
        return False

    # ---- Main walk --------------------------------------------------------

    def walk(
        self,
        nodes: list[dict[str, Any]],
        *,
        digests: dict[str, str],
        session: Any,
    ) -> None:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            self._check_node(node, digests=digests, session=session)

    def _check_node(
        self,
        node: dict[str, Any],
        *,
        digests: dict[str, str],
        session: Any,
    ) -> None:
        t = node.get("type")
        if t == "EnumerateCollectionNode":
            self._check_enumerate(node, digests=digests, session=session)
        elif t == "IndexNode":
            self._check_index(node, digests=digests, session=session)
        elif t == "TraversalNode":
            self._check_traversal(node, digests=digests, session=session)
        elif t == "JoinNode":
            # 3.12 merges index lookups into one node: each is checked as the
            # IndexNode it replaces, with the FILTERs after the join.
            # validate_plan has already refused a join it cannot read.
            for member in join_members(node) or []:
                self._check_index(member, digests=digests, session=session, anchor=node)
        elif t == "SubqueryNode":
            sub_plan = node.get("subquery") or {}
            sub_nodes = sub_plan.get("nodes") if isinstance(sub_plan, dict) else []
            if isinstance(sub_nodes, list):
                # Build a fresh walker so the inner ``CalculationNode``
                # index sees only the subquery's calcs — accepting a
                # filter from the outer scope would be a tenant-scope
                # leak vector.
                inner = _PlanWalker(
                    plan=sub_plan,
                    bind_vars=self.bind_vars,
                    manifest=self.manifest,
                    sharding_profile=self.sharding_profile,
                    collection_to_entity=self.collection_to_entity,
                    tenant_sentinel=self.tenant_sentinel,
                )
                inner.walk(sub_nodes, digests=digests, session=session)
        # Every other node passes here: in a schema with tenant data
        # validate_plan has already refused any that is not a pass-through
        # (tenant_plan_nodes.find_unchecked_node).

    def _check_enumerate(
        self,
        node: dict[str, Any],
        *,
        digests: dict[str, str],
        session: Any,
    ) -> None:
        coll = node.get("collection")
        if not isinstance(coll, str):
            return
        kind = self._layout_kind(coll)
        if kind in {"satellite", "system"}:
            return
        # Non-tenant-touching collections (global/unknown role on a
        # non-smartgraph layout, including edge collections absent from
        # the conceptual entity map) hold no tenant data to isolate —
        # Layer 5 has nothing to enforce. Mirrors the Layer 4
        # short-circuit for schemas with no tenant model and fixes false
        # UNCONSTRAINED_* refusals on single-tenant / non-tenant DBs.
        if not self._is_tenant_touching_collection(coll):
            return
        role = self._role_of_collection(coll)
        if role is EntityTenantRole.TENANT_ROOT:
            if self._has_tenant_root_predicate(node):
                return
            violation = TenantScopeViolation(
                code="TENANT_ROOT_UNCONSTRAINED",
                message=(f"Tenant-root collection {coll!r} scanned without @tenantKey predicate"),
                **digests,
            )
            _log_violation(violation, session=session)
            raise violation

        # Accept first: a tenant-field equality against ``@tenantId``
        # (parameter form) or the per-call sentinel (resolved-bind
        # form) — checking both the inline ``node["filter"]`` and any
        # standalone CalculationNode, descending only through AND. When
        # such a conjunct is present the scan is safe even if the query
        # *also* carries a mismatching literal (the AND with the
        # session value makes that conjunct return nothing — no leak).
        if self._has_tenant_predicate(node, coll):
            return

        literal_hit = self._has_mismatching_tenant_literal(node, coll)
        if literal_hit is not None:
            violation = TenantScopeViolation(
                code="LITERAL_TENANT_PREDICATE",
                message=(
                    f"{coll!r} scanned with a literal tenant predicate "
                    f"({literal_hit!r}); only the session @tenantId bind is "
                    "accepted"
                ),
                **digests,
            )
            _log_violation(violation, session=session)
            raise violation

        violation = TenantScopeViolation(
            code="UNCONSTRAINED_COLLECTION_SCAN",
            message=(f"{coll!r} scanned without @tenantId predicate (physical kind=" + kind + ")"),
            **digests,
        )
        _log_violation(violation, session=session)
        raise violation

    def _check_index(
        self,
        node: dict[str, Any],
        *,
        digests: dict[str, str],
        session: Any,
        anchor: dict[str, Any] | None = None,
    ) -> None:
        """*anchor* is the plan node the FILTERs follow, when *node* is a
        member of a ``JoinNode`` rather than in the plan itself."""
        coll = node.get("collection")
        if not isinstance(coll, str):
            return
        kind = self._layout_kind(coll)
        if kind in {"satellite", "system"}:
            return
        # See _check_enumerate: skip collections with no tenant data to
        # isolate so single-tenant / non-tenant edge indexes aren't
        # falsely refused with INDEX_MISSING_TENANT_PREDICATE.
        if not self._is_tenant_touching_collection(coll):
            return
        role = self._role_of_collection(coll)
        if role is EntityTenantRole.TENANT_ROOT:
            if _index_keyed_by_tenant_key(node, sentinel=self.tenant_key_sentinel):
                return
            violation = TenantScopeViolation(
                code="TENANT_ROOT_UNCONSTRAINED",
                message=(f"Tenant-root index lookup on {coll!r} not keyed by @tenantKey"),
                **digests,
            )
            _log_violation(violation, session=session)
            raise violation

        # A lookup by the tenant key is accepted on the tenant root only:
        # elsewhere a document whose _key equals the tenant key may belong
        # to any tenant.

        tenant_field = self._tenant_field_for(coll)
        # The tenant equality is in the index condition on every branch, or
        # (when the optimizer chose another index) in the filter it fused
        # into the node or a calculation, read through AND only as for a
        # scan.
        if not (
            index_covers_tenant(node, tenant_field, sentinel=self.tenant_sentinel)
            or self._has_tenant_predicate(node, coll, anchor=anchor)
        ):
            violation = TenantScopeViolation(
                code="INDEX_MISSING_TENANT_PREDICATE",
                message=(f"IndexNode on {coll!r} does not equality-match {tenant_field!r} == @tenantId"),
                **digests,
            )
            _log_violation(violation, session=session)
            raise violation

    def _check_traversal(
        self,
        node: dict[str, Any],
        *,
        digests: dict[str, str],
        session: Any,
    ) -> None:
        # 0) If none of the collections this traversal touches are
        # tenant-touching, there is nothing to isolate (single-tenant /
        # non-tenant schema, or a purely global subgraph). Without this
        # gate every traversal on a non-multi-tenant DB is falsely
        # refused: edge collections have no conceptual entity and thus
        # no GLOBAL role to short-circuit on, and the per-node enumerate/
        # index checks never see the traversal's collections.
        involved = self._traversal_all_collections(node)
        if involved and not any(self._is_tenant_touching_collection(c) for c in involved):
            return
        # 1) Every vertex collection in play is satellite → OK.
        vertex_colls = self._reachable_vertex_collections(node)
        if vertex_colls and all(self._layout_kind(c) == "satellite" for c in vertex_colls):
            return
        # 2) The graph is a disjoint smartgraph → OK.
        graph_name = traversal_graph_name(node)
        if graph_name and self._is_disjoint_smartgraph(graph_name):
            return
        # 3) It prunes at, and filters out, every vertex of another tenant → OK.
        if self._traversal_confined(node, vertex_colls):
            return
        violation = TenantScopeViolation(
            code="UNCONSTRAINED_TRAVERSAL",
            message=(
                "TraversalNode "
                f"graph={graph_name!r} vertex_collections={vertex_colls!r}"
                " is not constrained to the session tenant (no satellite-only "
                "path, no disjoint smartgraph, no PRUNE <v>.<field> != @tenantId "
                "with FILTER <v>.<field> == @tenantId)"
            ),
            **digests,
        )
        _log_violation(violation, session=session)
        raise violation

    def _traversal_all_collections(self, node: dict[str, Any]) -> list[str]:
        """All vertex + edge collections a TraversalNode may read. Used only
        to decide whether the traversal touches any tenant-scoped collection."""
        out: list[str] = []
        edges = node.get("edgeCollections")
        if isinstance(edges, list):
            out.extend(c for c in edges if isinstance(c, str))
        out.extend(self._reachable_vertex_collections(node))
        return list(dict.fromkeys(out))

    def _traversal_confined(self, node: dict[str, Any], vertex_colls: list[str]) -> bool:
        """Whether the traversal keeps to the session tenant
        (:func:`traversal_confined_to_tenant`) on the tenant field its
        tenant-scoped vertex collections share. A tenant-scoped collection
        with no tenant field adds none: the guard leaves out every vertex
        whose field is not the session tenant, those included."""
        vertex_var = (node.get("vertexOutVariable") or {}).get("name")
        fields = traversal_tenant_fields(
            vertex_colls, self.manifest, self.sharding_profile, self.collection_to_entity
        )
        if not isinstance(vertex_var, str) or len(fields) != 1:
            return False
        (field_name,) = fields
        return traversal_confined_to_tenant(
            node,
            vertex_var=vertex_var,
            tenant_field=field_name,
            sentinel=self.tenant_sentinel,
            filter_exprs=guarding_filter_exprs(self._nodes, node),
            root_collections=tenant_root_collections(
                schema_collections(self.manifest, self.sharding_profile, self.collection_to_entity),
                self.manifest,
                self.sharding_profile,
                self.collection_to_entity,
            ),
            key_sentinel=self.tenant_key_sentinel,
        )

    # ---- Predicate detection ---------------------------------------------

    def _has_tenant_predicate(
        self, enum_node: dict[str, Any], collection: str, *, anchor: dict[str, Any] | None = None
    ) -> bool:
        """Whether the plan constrains the EnumerateCollectionNode's
        output variable to the session tenant on the collection's
        tenant field.

        Inspects both the inline ``EnumerateCollectionNode.filter`` (the
        fused shape real ArangoDB emits) and each calculation a FILTER
        tests directly after the node (:func:`guarding_filter_exprs`),
        descending only through ``AND`` conjunctions.
        A conjunct is accepted when the tenant field is compared ``==``
        to either the ``@tenantId`` *parameter* or a *value* literal
        equal to the per-call ``tenant_sentinel``.
        """
        outvar = _outvar_name(enum_node)
        if not outvar:
            return False
        tenant_field = self._tenant_field_for(collection)
        if not tenant_field:
            return False
        inline = enum_node.get("filter")
        exprs = [inline] if isinstance(inline, dict) else []
        exprs += guarding_filter_exprs(self._nodes, anchor if anchor is not None else enum_node)
        for expr in exprs:
            if expr_scopes_tenant(expr, var_name=outvar, attr=tenant_field, sentinel=self.tenant_sentinel):
                return True
        return False

    def _has_mismatching_tenant_literal(
        self,
        enum_node: dict[str, Any],
        collection: str,
    ) -> Any:
        """Return a literal value if the plan compares the enum's tenant
        field against a string literal that is **not** the per-call
        sentinel — i.e. a caller-smuggled tenant id Layer 5 refuses to
        honour. A literal equal to the sentinel is the resolved
        ``@tenantId`` bind and is not flagged (and is handled by
        :meth:`_has_tenant_predicate` anyway). Descends through both
        ``AND`` and ``OR`` since a mismatching literal anywhere is
        suspicious.
        """
        outvar = _outvar_name(enum_node)
        if not outvar:
            return None
        tenant_field = self._tenant_field_for(collection)
        if not tenant_field:
            return None
        for expr in self._tenant_field_exprs(enum_node, outvar):
            literal = _expr_mismatching_tenant_literal(
                expr, var_name=outvar, attr=tenant_field, sentinel=self.tenant_sentinel
            )
            if literal is not None:
                return literal
        return None

    def _tenant_field_exprs(self, enum_node: dict[str, Any], outvar: str) -> list[dict[str, Any]]:
        """Expressions that may carry a smuggled tenant literal for
        *enum_node*: the inline fused ``filter`` plus every standalone
        CalculationNode's expression. Read only to choose the refusal code,
        so it is broad; what scopes a scan is narrower
        (:meth:`_has_tenant_predicate`).
        """
        exprs: list[dict[str, Any]] = []
        inline = enum_node.get("filter")
        if isinstance(inline, dict):
            exprs.append(inline)
        for calc in self._calc_by_outvar.values():
            e = _expr(calc)
            if e:
                exprs.append(e)
        return exprs

    def _has_tenant_root_predicate(self, enum_node: dict[str, Any]) -> bool:
        outvar = _outvar_name(enum_node)
        if not outvar:
            return False
        for calc in _guarding_calcs(self._nodes, enum_node):
            if _calc_matches_key_eq_session_bind(
                calc, outvar, "tenantKey", sentinel=self.tenant_key_sentinel
            ):
                return True
            if _calc_matches_key_eq_session_bind(calc, outvar, "tenantId", sentinel=self.tenant_sentinel):
                return True
        return False


# ---------------------------------------------------------------------------
# Pure expression-matchers (extracted so they're unit-testable)
# ---------------------------------------------------------------------------


def _outvar_name(node: dict[str, Any]) -> str | None:
    out = node.get("outVariable")
    if isinstance(out, dict):
        n = out.get("name")
        if isinstance(n, str) and n:
            return n
    return None


def _expr(node: dict[str, Any]) -> dict[str, Any]:
    e = node.get("expression")
    return e if isinstance(e, dict) else {}


def _is_attribute_access_on(
    expr: dict[str, Any],
    *,
    var_name: str,
    attr: str,
) -> bool:
    """Match ``<var_name>.<attr>`` — i.e. an ``attribute access`` node
    whose subNode is a ``reference`` to *var_name* and whose ``name``
    is *attr*."""
    if expr.get("type") != "attribute access":
        return False
    if expr.get("name") != attr:
        return False
    subs = expr.get("subNodes") or []
    if not subs or not isinstance(subs, list):
        return False
    inner = subs[0]
    if not isinstance(inner, dict):
        return False
    if inner.get("type") != "reference":
        return False
    return inner.get("name") == var_name


def _is_bindvar_named(expr: dict[str, Any], name: str) -> bool:
    """Match ``@<name>`` — a ``parameter`` node with ``name == name``."""
    return expr.get("type") == "parameter" and expr.get("name") == name


def _is_value_literal(expr: dict[str, Any]) -> bool:
    return expr.get("type") == "value"


def _value_of_literal(expr: dict[str, Any]) -> Any:
    return expr.get("value")


def _compare_eq_subnodes(expr: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """If *expr* is an equality compare, return its two operand subNodes."""
    if expr.get("type") not in {"compare ==", "n-ary compare"}:
        return None
    subs = expr.get("subNodes") or []
    if len(subs) != 2 or not all(isinstance(s, dict) for s in subs):
        return None
    return subs[0], subs[1]


def _calc_matches_tenant_eq_literal(
    calc: dict[str, Any],
    var_name: str,
    attr: str,
) -> Any:
    """If the calculation's expression is
    ``<var_name>.<attr> == <literal>``, return the literal. Else None.

    Treats the equality as symmetric and only fires when the literal
    operand is a ``value`` node — bind-var equality returns None and
    is the path :func:`_is_tenant_value_operand` accepts.
    """
    expr = _expr(calc)
    sides = _compare_eq_subnodes(expr)
    if sides is None:
        return None
    lhs, rhs = sides
    if _is_attribute_access_on(lhs, var_name=var_name, attr=attr) and _is_value_literal(rhs):
        return _value_of_literal(rhs)
    if _is_attribute_access_on(rhs, var_name=var_name, attr=attr) and _is_value_literal(lhs):
        return _value_of_literal(lhs)
    return None


def _is_tenant_value_operand(expr: dict[str, Any], *, sentinel: str | None) -> bool:
    """Operand that ties a comparison to the session tenant.

    Accepts the ``@tenantId`` bind *parameter* (the hand-crafted /
    plan-override shape, and any ArangoDB build that does not fold the
    bind) or a ``value`` literal equal to the per-call *sentinel* (the
    resolved-bind shape real EXPLAIN produces). A literal that is not
    the sentinel — including ``None`` sentinel — is rejected so a
    caller cannot smuggle another tenant's id as a literal.
    """
    return _is_session_bind_operand(expr, "tenantId", sentinel=sentinel)


def _is_session_bind_operand(expr: dict[str, Any], name: str, *, sentinel: str | None) -> bool:
    """The ``@<name>`` bind parameter, or the *sentinel* it was planned as."""
    if _is_bindvar_named(expr, name):
        return True
    return sentinel is not None and _is_value_literal(expr) and _value_of_literal(expr) == sentinel


def _eq_scopes_tenant(
    expr: dict[str, Any],
    *,
    var_name: str,
    attr: str,
    sentinel: str | None,
) -> bool:
    """``<var>.<attr> == (@tenantId | sentinel-literal)`` in either order."""
    sides = _compare_eq_subnodes(expr)
    if sides is None:
        return False
    lhs, rhs = sides
    return (
        _is_attribute_access_on(lhs, var_name=var_name, attr=attr)
        and _is_tenant_value_operand(rhs, sentinel=sentinel)
    ) or (
        _is_attribute_access_on(rhs, var_name=var_name, attr=attr)
        and _is_tenant_value_operand(lhs, sentinel=sentinel)
    )


def expr_scopes_tenant(
    expr: dict[str, Any],
    *,
    var_name: str,
    attr: str,
    sentinel: str | None,
) -> bool:
    """Whether *expr* constrains ``<var>.<attr>`` to the session tenant.

    A bare equality compare is checked directly. Conjunctions
    (``logical and`` / ``n-ary and``) are descended — a tenant
    predicate ANDed with anything still scopes the scan. ``OR`` is
    **never** descended: ``tenantId == @t OR x`` does not guarantee
    scoping, so it must not be accepted.
    """
    if not isinstance(expr, dict):
        return False
    if _eq_scopes_tenant(expr, var_name=var_name, attr=attr, sentinel=sentinel):
        return True
    if expr.get("type") in {"logical and", "n-ary and"}:
        for sub in expr.get("subNodes") or []:
            if isinstance(sub, dict) and expr_scopes_tenant(
                sub, var_name=var_name, attr=attr, sentinel=sentinel
            ):
                return True
    return False


# Plan nodes that may sit between a collection access and the FILTER that
# scopes it: none reorders or consumes rows. A NoResultsNode drops them all;
# the optimizer puts one after a scan whose filters contradict each other
# (the tenant's FILTER and another tenant's literal). A MaterializeNode fetches
# the documents of the rows an index lookup found, one for one.
_FILTER_RUN_NODE_TYPES = frozenset({"CalculationNode", "FilterNode", "NoResultsNode", "MaterializeNode"})


def guarding_filter_exprs(nodes: list[Any], node: dict[str, Any]) -> list[dict[str, Any]]:
    """The expressions that filter *node*'s rows before anything else reads
    them: each CalculationNode whose result a FilterNode tests, in the run
    of calculations and filters directly after *node* in *nodes* (plan
    order).

    A calculation the plan only computes (``LET m = d.t == @t`` used by a
    SORT, or negated by ``FILTER NOT m``) does not scope the rows. Nor does
    a FILTER behind a SORT, LIMIT, COLLECT, subquery or another loop: those
    have already read every tenant's rows by then (a LIMIT picks which
    rows survive). The filter the optimizer fused into the node itself is
    read by the caller.
    """
    return [e for e in (_expr(calc) for calc in _guarding_calcs(nodes, node)) if e]


def _guarding_calcs(nodes: list[Any], node: dict[str, Any]) -> list[dict[str, Any]]:
    """The CalculationNodes behind :func:`guarding_filter_exprs`."""
    start = next((i for i, n in enumerate(nodes) if n is node), None)
    if start is None:
        return []
    calcs: dict[str, dict[str, Any]] = {}
    tested: list[dict[str, Any]] = []
    for n in nodes[start + 1 :]:
        if not isinstance(n, dict) or n.get("type") not in _FILTER_RUN_NODE_TYPES:
            break
        if n.get("type") == "CalculationNode":
            name = _outvar_name(n)
            if name:
                calcs[name] = n
            continue
        in_var = n.get("inVariable")
        in_name = in_var.get("name") if isinstance(in_var, dict) else None
        calc = calcs.get(in_name) if isinstance(in_name, str) else None
        if calc is not None:
            tested.append(calc)
    return tested


def _expr_mismatching_tenant_literal(
    expr: dict[str, Any],
    *,
    var_name: str,
    attr: str,
    sentinel: str | None,
) -> Any:
    """Return a literal if *expr* compares ``<var>.<attr>`` to a string
    literal that is not the *sentinel*, else ``None``.

    Descends through both ``AND`` and ``OR`` — a mismatching literal
    anywhere in the predicate tree is a smuggling attempt. A literal
    equal to the sentinel is the resolved ``@tenantId`` bind and is not
    flagged.
    """
    if not isinstance(expr, dict):
        return None
    sides = _compare_eq_subnodes(expr)
    if sides is not None:
        lhs, rhs = sides
        for field_side, val_side in ((lhs, rhs), (rhs, lhs)):
            if _is_attribute_access_on(field_side, var_name=var_name, attr=attr) and _is_value_literal(
                val_side
            ):
                value = _value_of_literal(val_side)
                if sentinel is None or value != sentinel:
                    return value
    for sub in expr.get("subNodes") or []:
        if isinstance(sub, dict):
            hit = _expr_mismatching_tenant_literal(sub, var_name=var_name, attr=attr, sentinel=sentinel)
            if hit is not None:
                return hit
    return None


def _calc_matches_key_eq_session_bind(
    calc: dict[str, Any],
    var_name: str,
    bindvar_name: str,
    *,
    sentinel: str | None,
) -> bool:
    """``<var_name>._key == @<bindvar_name>`` (or its sentinel), either order."""
    sides = _compare_eq_subnodes(_expr(calc))
    if sides is None:
        return False
    lhs, rhs = sides
    return (
        _is_attribute_access_on(lhs, var_name=var_name, attr="_key")
        and _is_session_bind_operand(rhs, bindvar_name, sentinel=sentinel)
    ) or (
        _is_attribute_access_on(rhs, var_name=var_name, attr="_key")
        and _is_session_bind_operand(lhs, bindvar_name, sentinel=sentinel)
    )


def index_covers_tenant(
    node: dict[str, Any],
    tenant_field: str | None,
    *,
    sentinel: str | None = None,
) -> bool:
    """IndexNode condition references *tenant_field* == @tenantId.

    ArangoDB's IndexNode embeds the resolved index condition in
    ``node["condition"]["subNodes"]`` as an n-ary tree. Every row it
    selects must compare the ``attribute access`` against the
    ``@tenantId`` parameter or the resolved-bind *sentinel* literal
    (:func:`_condition_requires`).
    """
    if not tenant_field:
        return False
    outvar = _outvar_name(node)
    if not outvar:
        return False
    cond = node.get("condition")
    return _condition_covers_tenant(cond, outvar=outvar, tenant_field=tenant_field, sentinel=sentinel)


def _condition_covers_tenant(
    cond: Any,
    *,
    outvar: str,
    tenant_field: str,
    sentinel: str | None = None,
) -> bool:
    def tenant_eq(node: dict[str, Any]) -> bool:
        sides = _compare_eq_subnodes(node)
        if sides is None:
            return False
        lhs, rhs = sides
        return (
            _is_attribute_access_on(lhs, var_name=outvar, attr=tenant_field)
            and _is_tenant_value_operand(rhs, sentinel=sentinel)
        ) or (
            _is_attribute_access_on(rhs, var_name=outvar, attr=tenant_field)
            and _is_tenant_value_operand(lhs, sentinel=sentinel)
        )

    return _condition_requires(cond, tenant_eq)


def _condition_requires(cond: Any, leaf: Any) -> bool:
    """Whether every row the index condition *cond* selects satisfies one of
    its comparisons for which *leaf* holds.

    ArangoDB gives an IndexNode's condition in disjunctive form (an
    ``n-ary or`` of ``n-ary and`` branches). Under an AND one conjunct
    is enough; under an OR every branch needs one; any other node (a
    ``NOT``, a function call) proves nothing.
    """
    if not isinstance(cond, dict):
        return False
    if leaf(cond):
        return True
    subs = cond.get("subNodes") or []
    kind = cond.get("type")
    if kind in {"n-ary and", "logical and"}:
        return any(isinstance(sub, dict) and _condition_requires(sub, leaf) for sub in subs)
    if kind in {"n-ary or", "logical or"}:
        return bool(subs) and all(_condition_requires(sub, leaf) for sub in subs)
    return False


def _index_keyed_by_tenant_key(node: dict[str, Any], *, sentinel: str | None = None) -> bool:
    """IndexNode condition requires ``_key == @tenantKey`` (or its *sentinel*)."""
    outvar = _outvar_name(node)
    if not outvar:
        return False
    cond = node.get("condition")
    return _condition_keyed_by_tenant_key(cond, outvar=outvar, sentinel=sentinel)


def _condition_keyed_by_tenant_key(cond: Any, *, outvar: str, sentinel: str | None = None) -> bool:
    def key_eq(node: dict[str, Any]) -> bool:
        sides = _compare_eq_subnodes(node)
        if sides is None:
            return False
        lhs, rhs = sides
        return (
            _is_attribute_access_on(lhs, var_name=outvar, attr="_key")
            and _is_session_bind_operand(rhs, "tenantKey", sentinel=sentinel)
        ) or (
            _is_attribute_access_on(rhs, var_name=outvar, attr="_key")
            and _is_session_bind_operand(lhs, "tenantKey", sentinel=sentinel)
        )

    return _condition_requires(cond, key_eq)


def traversal_confined_to_tenant(
    node: dict[str, Any],
    *,
    vertex_var: str,
    tenant_field: str,
    sentinel: str | None,
    filter_exprs: list[dict[str, Any]],
    root_collections: Sequence[str] = (),
    key_sentinel: str | None = None,
) -> bool:
    """Whether a TraversalNode only reaches and yields the session tenant's
    vertices: its PRUNE holds for every vertex whose *tenant_field* is not
    the tenant, so the traversal never continues past one, and the vertex
    is required to be the tenant's, by the condition the optimizer fused
    into the node (every branch) or by a FILTER expression in the plan.

    A PRUNE alone still yields the vertex it stops at, and a FILTER alone
    still walks through other tenants' vertices to reach the tenant's, so
    a path would carry them: both are needed. A real plan holds the PRUNE
    in the node's ``expression``; ``options.prune`` is read for hand-built
    plans.

    One vertex outside the tenant field is the tenant's too: the session's
    own document in a tenant-root collection (*root_collections*), whose
    ``_id`` is ``<root>/<@tenantKey>``. The tenant root carries no tenant
    field, and AQL tests the PRUNE on the start vertex, so without it a
    traversal from ``MATCH (t:Tenant {_key: $tenantKey})`` would stop
    where it starts. Both halves may leave that one document out of the
    boundary (``<v>._id != CONCAT("<root>/", @tenantKey)`` in the PRUNE,
    ``OR <v>._id == …`` in the FILTER); *key_sentinel* is the value
    ``@tenantKey`` was planned as (:func:`validate_plan`).
    """

    def own_root(operand: dict[str, Any]) -> bool:
        return _is_own_root_id_operand(operand, root_collections=root_collections, key_sentinel=key_sentinel)

    prune = node.get("expression")
    if not isinstance(prune, dict):
        options = node.get("options")
        prune = options.get("prune") if isinstance(options, dict) else None
    if not _holds_outside_tenant(
        prune, var_name=vertex_var, attr=tenant_field, sentinel=sentinel, own_root=own_root
    ):
        return False

    def tenant_or_own_root(cond: dict[str, Any]) -> bool:
        return _eq_scopes_tenant(
            cond, var_name=vertex_var, attr=tenant_field, sentinel=sentinel
        ) or _compares_id_to_own_root(cond, "compare ==", var_name=vertex_var, own_root=own_root)

    if _condition_requires(node.get("condition"), tenant_or_own_root):
        return True
    return any(_condition_requires(expr, tenant_or_own_root) for expr in filter_exprs if expr)


def _is_own_root_id_operand(
    expr: dict[str, Any], *, root_collections: Sequence[str], key_sentinel: str | None
) -> bool:
    """The session's own tenant-root ``_id``: ``CONCAT("<root>/", @tenantKey)``
    with ``@tenantKey`` the bind parameter or its planned *key_sentinel*,
    or the ``"<root>/<sentinel>"`` value a real EXPLAIN folds it to. Any
    other literal, another tenant's key among them, is not."""
    if not root_collections:
        return False
    if _is_value_literal(expr):
        value = _value_of_literal(expr)
        return key_sentinel is not None and value in {f"{c}/{key_sentinel}" for c in root_collections}
    if expr.get("type") != "function call" or str(expr.get("name", "")).upper() != "CONCAT":
        return False
    call_subs = expr.get("subNodes") or []
    args_node = call_subs[0] if isinstance(call_subs, list) and len(call_subs) == 1 else None
    args = args_node.get("subNodes") if isinstance(args_node, dict) else None
    if not isinstance(args, list) or len(args) != 2 or not all(isinstance(a, dict) for a in args):
        return False
    prefix, key = args
    return (
        _is_value_literal(prefix)
        and _value_of_literal(prefix) in {f"{c}/" for c in root_collections}
        and _is_session_bind_operand(key, "tenantKey", sentinel=key_sentinel)
    )


def _compares_id_to_own_root(
    expr: Any, kind: str, *, var_name: str, own_root: Callable[[dict[str, Any]], bool]
) -> bool:
    """``<var>._id <kind> <own root id>`` in either order (*kind* is the
    plan's ``compare ==`` or ``compare !=``)."""
    if not isinstance(expr, dict) or expr.get("type") != kind:
        return False
    subs = expr.get("subNodes") or []
    if len(subs) != 2 or not all(isinstance(sub, dict) for sub in subs):
        return False
    lhs, rhs = subs
    return (_is_attribute_access_on(lhs, var_name=var_name, attr="_id") and own_root(rhs)) or (
        _is_attribute_access_on(rhs, var_name=var_name, attr="_id") and own_root(lhs)
    )


def _holds_outside_tenant(
    expr: Any,
    *,
    var_name: str,
    attr: str,
    sentinel: str | None,
    own_root: Callable[[dict[str, Any]], bool] | None = None,
) -> bool:
    """Whether *expr* is true for every vertex that is not the session
    tenant's: ``<var>.<attr> != @tenantId``, or an OR with such a branch,
    or an AND of such parts. ``<var>._id != <own root id>`` (*own_root*)
    is such a part too: it is true for every vertex but the session's own
    tenant document, which is the tenant's. Anything else proves
    nothing."""
    if not isinstance(expr, dict):
        return False
    if own_root is not None and _compares_id_to_own_root(
        expr, "compare !=", var_name=var_name, own_root=own_root
    ):
        return True
    if expr.get("type") == "compare !=":
        subs = expr.get("subNodes") or []
        if len(subs) == 2 and all(isinstance(sub, dict) for sub in subs):
            lhs, rhs = subs
            return (
                _is_attribute_access_on(lhs, var_name=var_name, attr=attr)
                and _is_tenant_value_operand(rhs, sentinel=sentinel)
            ) or (
                _is_attribute_access_on(rhs, var_name=var_name, attr=attr)
                and _is_tenant_value_operand(lhs, sentinel=sentinel)
            )
        return False
    subs = [sub for sub in expr.get("subNodes") or []]
    kind = expr.get("type")

    def holds(sub: Any) -> bool:
        return _holds_outside_tenant(sub, var_name=var_name, attr=attr, sentinel=sentinel, own_root=own_root)

    if kind in {"n-ary or", "logical or"}:
        return any(holds(sub) for sub in subs)
    if kind in {"n-ary and", "logical and"}:
        return bool(subs) and all(holds(sub) for sub in subs)
    return False


# ---------------------------------------------------------------------------
# Plan / bind-var coercion + digests + logging
# ---------------------------------------------------------------------------


def _coerce_plan(result: Any) -> Any:
    """``db.aql.explain`` returns ``{"plan": ..., "warnings": ...}`` in
    most python-arango versions; in older ones it returns the plan
    directly. Tolerate both shapes."""
    if isinstance(result, dict) and "plan" in result and isinstance(result["plan"], dict):
        return result["plan"]
    return result


def _digests(
    *,
    aql: str,
    bind_vars: dict[str, Any],
    plan: dict[str, Any] | None,
) -> dict[str, str]:
    aql_payload = aql + "\n" + json.dumps(bind_vars, sort_keys=True, default=str)
    aql_digest = hashlib.sha256(aql_payload.encode("utf-8")).hexdigest()
    if plan is None:
        plan_digest = ""
    else:
        plan_json = json.dumps(plan, sort_keys=True, default=str)
        plan_digest = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
    return {"aql_digest": aql_digest, "plan_digest": plan_digest}


def _log_violation(violation: TenantScopeViolation, *, session: Any) -> None:
    token_prefix = _session_token_prefix(session)
    logger.warning(
        "TENANT_SCOPE_VIOLATION code=%s session=%s tenant=%s aql_digest=%s plan_digest=%s message=%s",
        violation.code,
        token_prefix,
        getattr(session, "tenant_id", None),
        violation.aql_digest[:16],
        violation.plan_digest[:16],
        violation.message,
    )


def _log_pass(
    *,
    session: Any,
    aql_digest: str,
    plan_digest: str,
    cached: bool = False,
) -> None:
    token_prefix = _session_token_prefix(session)
    logger.info(
        "TENANT_SCOPE_OK session=%s tenant=%s aql_digest=%s plan_digest=%s cache=%s",
        token_prefix,
        getattr(session, "tenant_id", None),
        aql_digest[:16],
        plan_digest[:16],
        "hit" if cached else "miss",
    )


def _log_admin_bypass(
    *,
    session: Any,
    reason: str,
    aql_digest: str,
    plan_digest: str,
) -> None:
    """Record an honoured admin cross-tenant bypass (MT-7, PRD §10).

    Emitted at WARNING on the dedicated ``arango_cypher.tenant_audit``
    stream — a privilege-escalation event that must be independently
    alertable. Carries the mandatory bypass reason plus the same
    aql/plan digests as the normal audit lines so an auditor can replay
    exactly what ran.
    """
    audit_logger.warning(
        "ADMIN_CROSS_TENANT_BYPASS session=%s tenant=%s reason=%s aql_digest=%s plan_digest=%s",
        _session_token_prefix(session),
        getattr(session, "tenant_id", None),
        reason,
        aql_digest[:16],
        plan_digest[:16],
    )


def _session_token_prefix(session: Any) -> str:
    token = getattr(session, "token", "") or ""
    return token[:8] if token else "-"


__all__ = [
    "TenantScopeViolation",
    "plan_cache_stats",
    "reset_plan_cache",
    "validate_plan",
]
