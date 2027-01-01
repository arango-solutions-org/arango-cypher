# Disjoint SmartGraph Multi-Tenancy — PRD + Implementation Plan
Date: 2026-04-21  
Last updated: 2027-01-01  
Status: **Draft — Phase 1 (MT-0 / MT-1 / MT-5) shipped in Wave 7; Phase 2 (MT-2 / MT-3a / MT-4) shipped in Wave 8 (2026-05-27, PR #30); MT-3b (Layer 3 service-route wiring) + MT-6 (Layer 5 plan-shape LRU) + MT-7 (admin cross-tenant bypass + audit stream) shipped 2026-07-05.** All of Phase 3 is complete; only MT-8 (ongoing security review / red-team corpus) remains. Standalone document; to be merged into `python_prd.md` — see §Merge notes.

### Changelog
| Date | Changes |
|------|---------|
| 2027-01-01 | **ArangoDB 3.12 plans are read like 3.11 plans.** 3.12 loads attributes into variables of their own, so a tenant FILTER the optimizer did not fuse into the scan compared a variable, not `<var>.<tenant field>`, and Layer 5 refused valid queries (an `OR` over two indexed properties, for one). Both layers now read the plan through `resolve_loaded_attributes` (`tenant_plan_projections.py`), and a FILTER after a `MaterializeNode` counts as directly after its index lookup. CI runs the tenant live suites on 3.12 too. Live: `test_tenant_projections_live.py`. |
| 2027-01-01 | **A traversal from the tenant root reaches the tenant's documents.** AQL tests a traversal's PRUNE on its start vertex, and the tenant root document has no tenant field, so a traversal from `MATCH (t:Tenant {_key: $tenantKey})` returned nothing. Layer 4's boundary now keeps the session's own tenant document inside it (`AND v._id != CONCAT("<root>/", @tenantKey)` in the PRUNE, `OR v._id == …` in the FILTER) when the traversal may reach a tenant-root collection, and Layer 5 accepts that one document, by the `@tenantKey` sentinel, and no other (§7.2, §8.2). A traversal from global data still stops at its start. Live: `test_tenant_root_live.py`. |
| 2026-12-31 | **A tenant-bound session reads its own tenant document.** Layer 5 EXPLAINs `@tenantKey` as a sentinel, as it does `@tenantId`, so a real plan's `_key == @tenantKey` on the tenant root is recognised (before, every tenant-root read was refused on ArangoDB). Only the tenant root may be read by the tenant key, and a `tenantKey` bind must be the session's. A traversal from the root document still stops at it (§7.2). Live: `test_tenant_root_live.py`. |
| 2026-12-31 | **A shared collection is guarded as its most guarded entity.** In an LPG mapping a collection several entities share maps to its `TENANT_SCOPED` entity, else its `TENANT_ROOT`, for both Layer 4 and Layer 5 (§8.5), whatever order the mapping lists them in. |
| 2026-12-31 | **Counts in a tenant-bound session (§9.4).** `POST /explain` explains the Layer 4 rewrite, certified by Layer 5, without the plan's size estimates; `POST /aql-profile` returns no scan counts; `GET /schema/introspect` serves no document or edge counts; `GET /schema/statistics` refuses with 403 `UNSCOPED_STATISTICS`. |
| 2026-12-31 | **What the layers guard (§1.3).** The layers keep a tenant-bound session's queries inside its tenant; they are not access control between users, since the caller chooses the tenant (`/connect`, `/session/tenant`), holds the credentials, and sends the mapping. §4.2 records what Layer 1 builds; the summary table, key decisions, §1.1, §2.1 and §8.3 now say so. |
| 2026-12-26 | **Layer 5 refuses plan nodes it does not check.** In a schema with tenant data, a plan node that is neither checked nor a pass-through is refused (`UNCHECKED_PLAN_NODE`, `tenant_plan_nodes.py`): writes, path searches, views, vector search and unknown node types. Writes do not run in such a session until a write policy is designed (§13 item 4). A 3.12 `JoinNode` is checked, and rewritten by Layer 4, through its index lookups. |
| 2026-12-26 | **Only a FILTER directly after a scan scopes it.** Layer 4 and Layer 5 read a tenant test as scoping a node only from the filter fused into it and the FILTERs directly after it (`guarding_filter_exprs`); one the query only computes, or a FILTER behind a `SORT`, `LIMIT`, `COLLECT`, subquery or another loop, does not count. |
| 2026-12-26 | **Docs consistency pass.** Layer 4 row in the layer table now reads Done (it already did in §11). §7.4 and §8.5 give the shipped functions; §8.7 lists the refusal codes; §12.2 names the live suites that exist; §12.4 marks the benchmark script as planned. `safe_execute` is cited from the arango-query-core package. |
| 2026-12-25 | **Layer 5 plan checks (#143–#146, #149).** Layer 4 and Layer 5 read an already-scoped plan the same way (`expr_scopes_tenant` / `index_covers_tenant`). A traversal over edge collections is checked against every collection it may reach (`traversal_reachable_vertex_collections`, `tenant_plan_collections.py`). In a schema with tenant data, Layer 5 refuses reads by document id (`DOCUMENT_CALL`, `DYNAMIC_FUNCTION_CALL`, `USER_FUNCTION_CALL`) and collection-level calls (`COLLECTION_COUNT_CALL`, `COLLECTION_LIST_CALL`, `PREGEL_RESULT_CALL`; #149, released in v0.4.6). A plan-shape certification holds only for its own bind values: the cache key covers every bind except `@tenantId` (cache moved to `tenant_plan_cache.py`). |
| 2026-12-13 | **MT-7 — an admin session needs a server-listed user.** `/connect` grants `isAdmin` only to a user listed in `ARANGO_CYPHER_ADMIN_USERS` (empty by default); otherwise 403 `admin_not_allowed`. |
| 2026-11-23 | **Layer 5 reads index conditions and traversals as real plans give them.** An index condition is scoped branch by branch (`_condition_requires`); a traversal keeps to the tenant with a PRUNE and a FILTER (`traversal_confined_to_tenant`). Tenant checks in Layer 3 read a string literal's decoded value. |
| 2026-07-05 | **MT-8 (start) — red-team corpus seeded.** `tests/test_redteam_tenant_corpus.py` is the single, extensible registry of known cross-tenant escape attempts that Layer 5 must refuse — organised by the PRD threat model (T1/T2/T4/T5/T7) with hand-crafted EXPLAIN plans, plus MT-7 privilege-escalation vectors (non-admin bypass, admin-without-reason) and an MT-6×MT-7 cache-poisoning guard (an admin bypass must never leave a certification a later non-admin call could reuse). Workflow: a new escape is added as a failing case here first, then closed in `tenant_plan_validator.py`. Also hardened test isolation: reloading `arango_cypher.service` now restores the full submodule tree (`tests/helpers/service_reload.py`), fixing a cross-file leak that let stale reloaded route modules dodge monkeypatching. |
| 2026-07-05 | **MT-7 — admin cross-tenant bypass + audit stream.** `/execute` + `/execute-aql` accept `cross_tenant` + `bypass_reason` body fields. `_resolve_admin_bypass` gates at the trust boundary (403 `ADMIN_REQUIRED` for non-admins, 422 `BYPASS_REASON_REQUIRED` when no reason). An authorised bypass skips Layer 4 (avoids re-injecting a tenant predicate) and threads `admin_bypass`/`bypass_reason` through `safe_execute` into `validate_plan`, which skips the tenant-scope walk + bind-var gate while still enforcing structural EXPLAIN checks (`EXPLAIN_FAILED` / `EXPLAIN_MALFORMED`), and emits `ADMIN_CROSS_TENANT_BYPASS` to the dedicated `arango_cypher.tenant_audit` logger. `is_admin` is re-checked at Layer 5 as defence in depth; the plan-shape cache is skipped for bypass calls. Tests: `tests/test_tenant_admin_bypass.py` + `/execute-aql` gating in `tests/test_session_tenant_binding.py`. |
| 2026-07-05 | **MT-6 — Layer 5 plan-shape certification LRU.** `arango_cypher/tenant_plan_validator.py` gains `_PlanCertificationCache`: `validate_plan` now memoises structural PASSes keyed by `sha256(aql + schema-fingerprint)`, so a repeat of the same `(aql, schema)` shape skips the EXPLAIN round-trip + plan walk. Safe because the EXPLAIN sentinel makes the plan shape tenant-value-independent, the key fingerprints every schema input the walker reads (so a schema change auto-invalidates), only structural passes are cached, and the per-call bind-var gate (`NO_SESSION_TENANT` / `TENANT_BIND_MISMATCH`) runs on every call incl. cache hits. Bounded thread-safe LRU (`TENANT_PLAN_CACHE_SIZE`, `TENANT_PLAN_CACHE_TTL_SECONDS`); `plan_cache_stats()` / `reset_plan_cache()` for observability + tests. Every pass still logs the plan digest with a `cache=hit|miss` marker. Tests: `tests/test_tenant_plan_cache.py`. |
| 2026-07-05 | **MT-3b — Layer 3 (Cypher AST tenant injection) wired into the service.** Added `apply_layer3_rewrite` to `arango_cypher/service/safe_exec.py` (mirrors the Layer-4 `apply_layer4_rewrite` adapter) and invoked it from `POST /nl2cypher`: for a tenant-bound session with a mapping, the generated Cypher is rewritten so every tenant-scoped node pattern carries a `$tenantId` / `$tenantKey` bind predicate before it is returned. Rewrites are surfaced on the response as `tenantRewrites`; a literal tenant predicate / unknown label raises `TenantScopeRewriteRejection` → HTTP 403; the traversal-path / multi-label cases MT-3a defers raise `TenantScopeRewriteIncomplete` and fall back to the original Cypher (Layer 5 remains the fail-closed boundary at execute). `parse_cypher` now returns the normalized source (`ParseResult.normalized`) so the offset-based rewriter is fed the exact string its tree was built from. Tests: `tests/test_service_layer3_tenant_injection.py` (adapter gating) + `TestNl2CypherLayer3Injection` in `tests/test_session_tenant_binding.py` (route HTTP contract). |
| 2026-04-27 | **Documented `metadata.multitenancy` + `physicalEnforcement` consumption (docs-only).** §3 extended with new §3.1 that specifies the `metadata.multitenancy` block shipped upstream in mapper PR #17 / analyzer `0.6.0` (style, `tenantKey[]`, `tenantKeyCollections`, `physicalEnforcement`, `evidence`), which fields the guardrail reads, how `physicalEnforcement` is used for log-triage labelling (data-leak vs. translation-quality) without being promoted to a Layer-5 gate, and the back-compat fallback for analyzers older than `0.6`. Added §3.2 summary table mapping each upstream metadata block (`tenantScope`, `shardingProfile`, `multitenancy`, `shardFamilies`) to the guardrail field that consumes it and the layer where that consumption happens. Closes the gap flagged in the post-Wave-6a code-quality audit where these signals were consumed by `tenant_guardrail.py` but not documented in the PRD. |
| 2026-04-21 | Initial draft. Captures the six-layer tenant-safety architecture for ad-hoc NL queries against a disjoint-SmartGraph + satellite-collection multi-tenant schema. Supersedes no prior document; extends the existing tenant guardrail (`arango_cypher/nl2cypher/tenant_guardrail.py`, `tenant_scope.py`) with algorithmic AST rewriting and an EXPLAIN-plan gate. |

---

## Executive summary

When the `arango-cypher-py` service is deployed against a multi-tenant ArangoDB graph, tenant users issue natural-language questions that the service translates into Cypher, then into AQL, then executes. **Without additional safeguards, two failure modes let a tenant user read data belonging to another tenant:**

1. **Underconstraint** — the LLM omits a tenant filter ("show me all employees" translates to `MATCH (e:Employee) RETURN e`).
2. **Injection** — the user names another tenant in the prompt, and the LLM dutifully obliges ("show me employees where `TENANT_HEX_ID = 'B...'`").

These are classified as **data-leak-class defects**, not translation-quality nits. The existing tenant guardrail (Wave 4r, shipped 2026-04-20) addresses them with a prompt + regex-postcheck + LLM retry loop — necessary but insufficient, because it relies on the LLM eventually doing the right thing.

This PRD specifies a six-layer defense-in-depth architecture that keeps every query of a tenant-bound session inside its tenant, **structurally**, independent of LLM behavior. The layers are a guardrail for the tenant a caller chooses, not access control between the database's users (§1.3):

| # | Layer | Mechanism | Status |
|---|---|---|---|
| 0 | Storage | Disjoint SmartGraphs (per-tenant shard key) + satellite collections (tenant-independent reference data) | **Partial** — `metadata.shardingProfile` / `multitenancy` / `shardFamilies` adopted from analyzer ≥0.5.0 (see §3) |
| 1 | Session | `@tenantId` is the session's tenant, injected by the server; a query's request body cannot override it | **Done** (Wave 7, MT-1) — the caller binds the tenant at `POST /connect` or `POST /session/tenant`, checked to exist in `Tenant`; body tenant ignored in tenant-user mode. Binding it from an authenticated identity is not built (§4.2) |
| 2 | LLM | Manifest-aware prompt + few-shot + regex postcheck + retry | **Done** (Wave 4r, 2026-04-20) |
| 3 | Cypher AST | Algorithmic tenant-predicate injection on the parsed Cypher, before transpilation | **Done** — core MT-3a (Wave 8, PR #30); service-route wiring MT-3b (2026-07-05) via `apply_layer3_rewrite` in `/nl2cypher` |
| 4 | AQL AST | Tenant-predicate injection on the transpiled AQL; covers the NL→AQL direct path and `/execute-aql` | **Done** (Wave 8, MT-4, PR #30) — `tenant_ast_aql.py`; wired via `apply_layer4_rewrite` |
| 5 | Pre-execute | EXPLAIN-plan validator that refuses any plan scanning a tenant-scoped collection without a bind-var tenant predicate | **Done** (Wave 7, MT-5) — `tenant_plan_validator.py`; wired on `/execute`, `/execute-aql`, `/aql-profile` |
| 6 | Execute | `db.aql.execute(query, bind_vars={**client, "tenantId": session.tenant_id})` (session value wins) | **Done** (Wave 7, MT-5) — `safe_execute` in the arango-query-core package (`arango_query_core.exec`) + service adapter |

**Key decisions:**

- **A guardrail, not access control.** The caller chooses the session's tenant and holds the database credentials, so the layers keep an honest caller's queries inside the chosen tenant; separating tenants' users from each other is the job of ArangoDB permissions or a gateway in front of the service (§1.3).
- **Layer 5 is the security boundary** for the queries of a tenant-bound session. Layers 3 and 4 exist for transparency (the user sees the rewritten Cypher/AQL), developer ergonomics, and defense-in-depth — but the only check that matters for audit is the EXPLAIN-plan validator. If Layer 5 passes, the query is safe by the definition of "safe" below; if it fails, the query does not run.
- **Fail-closed everywhere.** Unknown entity labels, missing manifest entries, unparseable plans, and any ambiguity cause refusal, not a permissive fallback. The only way to relax the boundary is an explicit admin role with its own audited pipeline (§8).
- **The LLM is never trusted.** Layer 2 reduces retry burden on Layers 3–5 but is not counted as a defense for audit purposes.
- **Storage layout is a schema-mapper concern.** The mapper must surface each collection's `physicalLayout.kind` (`smartgraph` / `satellite` / `regular` / `system`), `smartGraphAttribute`, `isDisjoint`, and `graphName`, plus each entity's `tenantScope.scopingPathFromTenant`. Everything downstream reads from this manifest.
- **Bind-variables only.** The tenant identifier is always passed as a bind variable (`@tenantId`), never inlined as a literal. The literal never appears in a query string that leaves the server. Layer 5 refuses plans that encode a tenant constraint as a string literal.

---

## 1) Problem statement

### 1.1 Threat model

The service runs against an ArangoDB database holding data for multiple tenants. Each session is bound to at most one tenant, which the caller chooses (§1.3). The threat model covers what a query of a tenant-bound session can read:

| ID | Threat | Defeated by |
|---|---|---|
| T1 | **Underconstraint** — LLM omits the tenant filter | L2 (detects), L3/L4 (rewrites), L5 (refuses) |
| T2 | **Injection** — user supplies another tenant's literal in the NL prompt | L3/L4 (rewrites literal → bind), L5 (refuses literal predicate) |
| T3 | **Traversal escape** — query walks an edge collection into another tenant | L0 (disjoint shard boundary for SmartGraph edges), L4 (constrains traversal), L5 (refuses unconstrained `TraversalNode`) |
| T4 | **Body-supplied tenant context** — user overrides session tenant via request body | L1 (server ignores body-supplied tenant) |
| T5 | **Direct AQL bypass** — NL→AQL path and `/execute-aql` skip the Cypher pipeline | L4 (AQL AST pass still runs), L5 (applies to every execute) |
| T6 | **Aggregation leakage** — answer is a scalar (`COUNT`, `AVG`) spanning tenants | L3/L4/L5 (same rewriting and validation apply to subqueries and aggregation); L5 refuses `LENGTH(collection)` / `COLLECTION_COUNT()` and `COLLECTIONS()`, which have no scan in the plan to scope |
| T7 | **Bind-var override** — user supplies `@tenantId` in request body | L6 (spread order guarantees session value wins) |
| T8 | **Satellite write exposure** — tenant user writes to a satellite collection | Out of scope for this PRD; writes against satellite collections are governed by ArangoDB role-based permissions at the DB layer |
| T9 | **Read by id** — `DOCUMENT()`, `CALL()` / `APPLY()` or a user-defined function reads a document by its id, or `PREGEL_RESULT()` a job's results, with no collection access in the plan to scope | L5 (refuses the call in a schema with tenant data) |

Out-of-scope for this PRD:

- Side-channel attacks (timing, cache) — addressed by standard ArangoDB deployment practices.
- Compromised service operators with admin keys.
- Attacks on the LLM provider (prompt-injection into the provider itself).
- Tenant-to-tenant collusion where two tenants intentionally pool a single account.

### 1.2 What "safe" means

A query is **safe** if, for every collection it reads, one of the following holds:

1. The collection's `physicalLayout.kind == "satellite"`, OR
2. The collection's `physicalLayout.kind == "smartgraph"` AND the plan's access node carries an index condition or filter of the form `doc.<smartGraphAttribute> == @tenantId` where `@tenantId` is a bind variable whose value equals the session's tenant identifier, OR
3. The collection is `TENANT_ROOT` (i.e., the `Tenant` collection itself) AND the access is keyed by `@tenantKey` (the session tenant's `_key`), OR
4. The access occurs inside a subquery or traversal whose enclosing constraint already satisfies (2) and guarantees every document visited carries `@tenantId`.

All other cases are **unsafe** and must be refused before execution.

### 1.3 What the layers guard, and what they do not

The layers keep every query of a tenant-bound session inside that session's tenant, whatever the LLM writes and whatever AQL the caller submits. That makes them a guardrail for callers who use the service as intended: an analyst, an NL front end or an agent working on one tenant's data cannot reach another tenant's data by a missing filter, a literal, a traversal or a bind value. They are not access control between the database's users:

- **The caller chooses the tenant.** `POST /connect` takes `tenantId` / `tenantKey`, and `POST /session/tenant` rebinds the session or clears it. The service checks only that the tenant's document exists in `Tenant`. A platform session (`POST /connect/platform`) starts unbound.
- **The caller holds the credentials.** A session runs as the ArangoDB user who connected, or as the platform user. That user can read whatever ArangoDB grants them, through an unbound session or any other client.
- **The schema comes with the request.** Layers 4 and 5 build the tenant manifest from the mapping sent with each query.

So keeping one tenant's users out of another tenant's data is a deployment's job, not this service's: give each tenant's users an ArangoDB user whose permissions cover only that tenant's data (a database per tenant, or collection-level grants), or put a gateway in front of the service that authenticates the user and binds the tenant and the mapping on the server. Binding the tenant from an authenticated identity inside the service (§4.2) is not built.

---

## 2) Architecture

### 2.1 Pipeline (corrected layer order)

```
[Session]                       ── Layer 1 (bound per session, never from a query's body)
         │
         ▼   tenant_id, tenant_key
[NL]
  │
  ▼ Layer 2: prompt + few-shot + LLM + manifest-aware retry
[generated Cypher]
  │
  ▼ Layer 3: Cypher AST tenant injection         ← NEW
[scoped Cypher]
  │
  ▼ Transpile Cypher → AQL
[AQL]
  │
  ▼ Layer 4: AQL AST tenant injection            ← NEW
[scoped AQL]
  │
  ▼ Layer 5: EXPLAIN-plan validator (fail gate)  ← NEW
[verified AQL]
  │
  ▼ Layer 6: execute with @tenantId bind from session
[results]
```

For the **NL→AQL direct path** (§1.3 of `python_prd.md`), Layer 3 is skipped (no Cypher exists). Layer 4 still runs, and Layer 5 is unconditional. Consequence: NL→AQL is no less safe than NL→Cypher→AQL, because the safety boundary is at Layer 5.

For **raw AQL submissions** via `/execute-aql`, Layers 2–4 are skipped; Layers 5 and 6 run unconditionally.

### 2.2 Layering invariants

- Every layer is **purely additive** — it can only tighten constraints, never loosen them.
- Every layer is **independently testable** — Layer 5 is tested against plans hand-crafted to bypass Layers 3–4, and must refuse them.
- Every layer is **fail-closed** — on any internal error, ambiguity, or missing input, the layer must refuse rather than permit.

---

## 3) Schema mapper requirements

For the AST passes and the EXPLAIN validator to operate, the mapping bundle produced by `arangodb-schema-analyzer` must expose, per collection:

```jsonc
{
  "Employee": {
    "collectionName": "Employee",
    "physicalLayout": {
      "kind": "smartgraph",
      "smartGraphAttribute": "TENANT_HEX_ID",
      "isDisjoint": true,
      "graphName": "TenantGraph"
    },
    "tenantScope": {
      "role": "TENANT_SCOPED",
      "denormField": "TENANT_HEX_ID",
      "scopingPathFromTenant": [
        "TENANTUSERTENANT",
        "GSUITEUSERTENANTUSER"
      ]
    }
  },
  "Country": {
    "collectionName": "Country",
    "physicalLayout": { "kind": "satellite" },
    "tenantScope": { "role": "GLOBAL", "denormField": null }
  },
  "Tenant": {
    "collectionName": "Tenant",
    "physicalLayout": { "kind": "smartgraph", "smartGraphAttribute": "_key", "isDisjoint": true, "graphName": "TenantGraph" },
    "tenantScope": { "role": "TENANT_ROOT", "denormField": null }
  }
}
```

**What the mapper already provides** (as of 2026-04-23, `arangodb-schema-analyzer>=0.5.0`):

- `tenantScope.role` — `TENANT_ROOT` / `TENANT_SCOPED` / `GLOBAL`, classified by `analyze_tenant_scope` with `analyzer>=0.4` annotations or local heuristic fallback.
- `tenantScope.denormField` — name of the denormalised tenant-reference field when present.
- `collectionName`, `properties`, `style`, `typeField`, `typeValue`, statistics.
- **`metadata.shardingProfile`** (analyzer v0.5 / upstream PRD §6.2 bullet 3) — one-shot database-level classification into exactly one of `OneShard`, `DisjointSmartGraph`, `SmartGraph`, `SatelliteGraph`, `Sharded`, with per-graph evidence (`smartGraphAttribute`, `isDisjoint`, `graphName`, `shardKeys`, `numberOfShards`, `replicationFactor`) and per-collection `kind` buckets (`smartgraph` / `satellite` / `regular` / `system` / `tenant-root`). See [`arango-schema-mapper` PRD §6.2][upstream-prd-62] and the downstream tracking doc [`docs/schema_analyzer_issues/08-emit-physical-layout-and-shard-topology.md`][08-issue].

**Work-Package MT-0: schema-mapper uplift — SUPERSEDED (2026-04-23).**

Originally MT-0 was going to compute `physicalLayout.kind`, `smartGraphAttribute`, `isDisjoint`, `graphName`, and `scopingPathFromTenant` locally in `schema_acquire.py` against live DB properties. This is now fully covered upstream by `metadata.shardingProfile` emitted by `arangodb-schema-analyzer>=0.5.0`:

| Originally-planned local field | Now sourced from |
|---|---|
| `physicalLayout.kind` (per collection) | `metadata.shardingProfile.members[collection].kind` |
| `physicalLayout.smartGraphAttribute` | `metadata.shardingProfile.graphs[*].smartGraphAttribute` |
| `physicalLayout.isDisjoint` | `metadata.shardingProfile.graphs[*].isDisjoint` |
| `physicalLayout.graphName` | `metadata.shardingProfile.graphs[*].name` |
| Database-level deployment style (new) | `metadata.shardingProfile.style` ∈ {OneShard, DisjointSmartGraph, SmartGraph, SatelliteGraph, Sharded} |

Adoption in this repo:

- `arango_cypher/schema_acquire.py::acquire_mapping_bundle` logs `shardingProfile.style` at INFO on every acquisition, and escalates to WARNING when `status == "degraded"` (analyzer signalled incomplete evidence).
- `arango_cypher/nl2cypher/_core.py::_build_schema_summary` renders a conceptual, one-line deployment hint derived from `shardingProfile.style` into the LLM prompt (see `_deployment_style_hint`), without leaking physical details.
- The Layer-5 EXPLAIN-plan validator (§7) will read `shardingProfile.style` once at session start: `OneShard` / `SatelliteGraph` ⇒ no shard-key enforcement; `DisjointSmartGraph` ⇒ hard-enforce; `SmartGraph` / `Sharded` ⇒ soft-enforce with warnings.

The remaining `tenantScope.scopingPathFromTenant` item (BFS-derived edge path from `Tenant` to a scoped entity) is **not** yet covered upstream. It stays in this PRD as a separate work item (to be tracked when MT-1/5 lands) and remains a local computation on top of the upstream `tenantScope` annotation.

### 3.1 Upstream `metadata.multitenancy` — database-level classification

Alongside `metadata.shardingProfile` (which describes the cluster-physical story — sharding strategy, smart-graph attributes, per-collection kind), `arangodb-schema-analyzer >= 0.6.0` emits a separate `metadata.multitenancy` block that classifies the database's **multi-tenant deployment style**. Shipped in mapper PR #17 (upstream PRD §6.2 bullet 4), consumed locally since 2026-04-23.

Shape:

```jsonc
{
  "metadata": {
    "multitenancy": {
      "style": "disjoint_smartgraph" |
               "shard_key" |
               "discriminator_field" |
               "collection_per_tenant" |
               "database_per_tenant" |
               "unknown_single_db" |
               "none",
      "tenantKey": ["TENANT_HEX_ID", "TENANT_ID", "tenantId"],
      "tenantKeyCollections": ["Employee", "Device", "AppInstance", ...],
      "physicalEnforcement": true | false,
      "evidence": { "...opaque rationale for the classification..." }
    }
  }
}
```

Field semantics used by the guardrail:

| Field | Meaning | Consumer |
|---|---|---|
| `style` | One of seven categorical classifications. `none` means the analyzer found no tenancy signal at all (or saw only a single tenant); `unknown_single_db` means tenancy is present but the style could not be pinned. Any other value is a concrete deployment pattern. | `tenant_guardrail.multitenancy_physical_enforcement` treats `style in {none, absent}` as "no signal, fall back to heuristic / Layer 2". |
| `tenantKey` | Ordered list of property names used to denormalise the tenant reference across collections (`TENANT_HEX_ID` first, fall-throughs after). | `tenant_scope.analyze_tenant_scope` extends its discovery regex with these names so a non-conventional tenant-column name is still recognised. |
| `tenantKeyCollections` | Collections that carry a denormalised tenant column drawn from `tenantKey`. | Informational today; candidate signal for a future Layer 3 denorm-filter optimisation pass. |
| `physicalEnforcement` | Whether the deployment's storage layer physically prevents cross-tenant reads. `True` for `disjoint_smartgraph` and `shard_key`; `False` for `discriminator_field`. `null` / absent for older analyzer versions or `style == "none"`. | `tenant_guardrail.TenantScopeViolation.physical_enforcement` surfaces this on every violation — `True` means a guardrail miss is a translation-quality concern (storage still blocks the leak), `False` / `None` means the guardrail is the only defense and a miss is a data-leak-class defect. |
| `evidence` | Free-form blob with the analyzer's rationale (collections with shard keys, column-value entropy, etc.). | Logged at DEBUG for debugging the classification; never consumed programmatically. |

**Why this is distinct from `tenantScope`.** `tenantScope` is a per-entity annotation (is `Employee` scoped? `GLOBAL`? `TENANT_ROOT`?) that drives per-query rewrite decisions; `metadata.multitenancy` is a per-database classification that drives per-session audit decisions. The two are complementary and are consumed in different layers:

| Consumer | Reads | Layer |
|---|---|---|
| `nl2cypher/tenant_scope.py::analyze_tenant_scope` | `tenantScope.role`, `tenantScope.tenantField`, `metadata.multitenancy.tenantKey[]` | Layer 2 prompt + Layer 3 AST rewrite (future) |
| `tenant_guardrail.multitenancy_physical_enforcement` | `metadata.multitenancy.style`, `metadata.multitenancy.physicalEnforcement` | Layer 2 postcheck violation label |
| `schema_acquire.acquire_mapping_bundle` | `metadata.multitenancy.style` | INFO log on every acquisition |

**`physicalEnforcement` is NOT a Layer 5 gate.** The guardrail surfaces the field on violations for log-triage purposes, but `physicalEnforcement=True` does **not** relax any of the Layer 3 / Layer 4 / Layer 5 checks — Layer 5 still refuses plans that scan a tenant-scoped collection without a bind-var tenant predicate, regardless of the underlying storage story. The reasoning is defence in depth: shard-key enforcement only covers scans through the graph; a direct `FOR d IN Employee` against the collection API still returns cross-tenant rows on a SmartGraph deployment. Disjoint-SmartGraph is the only style where storage alone would be sufficient, and even there we want the query-level refusal as a belt-and-suspenders signal for audit.

**Back-compat for older analyzers.** When the bundle lacks `metadata.multitenancy` (analyzer < 0.6), the guardrail returns `None` and logs at DEBUG; callers treat the field as "no signal" and fall back to the `has_tenant_entity` heuristic plus Layer 2 prompt + postcheck. No hard error.

### 3.2 Section summary — what each block gives the guardrail

| Block | Scope | Field the guardrail reads | Purpose |
|---|---|---|---|
| `physicalMapping.entities[*].tenantScope` | Per-entity | `role`, `tenantField` | Classify each label referenced by a query as `TENANT_ROOT` / `TENANT_SCOPED` / `GLOBAL`; accept a denorm-field filter as scope satisfaction. |
| `metadata.shardingProfile` | Per-database | `style`, per-collection `kind` | Surface a conceptual deployment hint to the LLM; drive the Layer-5 validator's sharding-vs-satellite branching. |
| `metadata.multitenancy` | Per-database | `style`, `tenantKey[]`, `physicalEnforcement` | Extend tenant-column discovery with the upstream key list; label each violation as data-leak vs. translation-quality. |
| `physicalMapping.shardFamilies` | Per-database | `members[]`, `discriminator`, `sharedProperties` | Render shard-family groupings into the LLM prompt (reduces the per-tenant-collection blowup in schema summaries). |

All four blocks are consumed lazily — a missing block is silently treated as "no signal" and the guardrail falls back to the heuristic tier. No hard dependency on any single analyzer feature flag.

[upstream-prd-62]: https://github.com/ArthurKeen/arango-schema-mapper/blob/main/docs/PRD.md
[08-issue]: schema_analyzer_issues/08-emit-physical-layout-and-shard-topology.md

---

## 4) Layer 1 — Session-bound `@tenantId`

### 4.1 Requirement

The tenant identifier used for every query in a session is set at authentication time and is **never** sourced from the request body thereafter. The service's existing `tenant_context` HTTP payload (used by `/nl2cypher` and `/nl2aql`) becomes a **debug-only input**, controlled by an explicit server-side flag.

### 4.2 Changes

**Status (2026-12-31).** Built: the explicit `tenantId` / `tenantKey` on `POST /connect` and `POST /session/tenant`, checked to exist in `Tenant`, and the tenant-user-mode handling of a body `tenant_context` (item 2). Not built: checking that the user may access the tenant, and binding the tenant from a token claim or a platform header. The caller chooses the tenant (§1.3).

1. **Session model.** Extend the authenticated session (see `_get_session` in `service.py`) to carry `tenant_id: str` and `tenant_key: str` set at `/connect`. The identifier source is one of:
   - An explicit `tenantId` parameter on `/connect`, validated against a tenant the authenticated user is authorised to access.
   - A claim in the auth token (when deployed behind a token issuer that binds tenants to users).
   - A header injected by the platform ingress (when deployed on the ArangoDB Platform with tenant-scoped routing).

   The exact source is deployment-dependent. The service treats it as opaque and the schema mapper confirms the tenant document exists before completing `/connect`. Sessions for unknown tenants are rejected.

2. **Endpoint hardening.** Every endpoint that currently accepts `tenant_context` in the body (`/nl2cypher`, `/nl2aql`) changes behavior:
   - In **workbench mode** (`ARANGO_CYPHER_WORKBENCH=1` or equivalent), the body value is honored.
   - In **tenant-user mode** (default), the body value is silently ignored; the server injects its session-bound tenant on every call. A log line is emitted at WARN if the body tried to supply a different tenant.

3. **Admin role.** A separate `admin` session flag exists for operator queries that legitimately span tenants. Admin sessions still go through Layers 3–5 but the validator's refusal rule is relaxed to "must have a `tenantId` predicate *or* be flagged `?cross_tenant=1` explicitly with a bypass reason logged." Admin is never the default.

### 4.3 Tests

- `test_layer1_session_tenant_is_authoritative`: body-supplied `tenant_context` differs from session; request executes against session tenant; WARN is logged.
- `test_layer1_workbench_mode_honors_body`: same request in workbench mode; executes against body tenant.
- `test_layer1_admin_cross_tenant_requires_flag`: admin session without `?cross_tenant=1` gets the same refusal as a tenant user; with the flag, it succeeds and the bypass is logged.
- `test_layer1_unknown_tenant_rejected_at_connect`: `/connect` with a `tenantId` for a tenant that does not exist in the `Tenant` collection returns 403.

---

## 5) Layer 2 — NL prompt + manifest-aware guardrail (existing)

### 5.1 Current state

Shipped in Wave 4r (2026-04-20):

- `arango_cypher/nl2cypher/tenant_guardrail.py` — `TenantContext`, `check_tenant_scope`, `prompt_section`.
- `arango_cypher/nl2cypher/tenant_scope.py` — `analyze_tenant_scope`, `EntityTenantRole`, `TenantScopeManifest`.
- Integrated into `_call_llm_with_retry` after parse and EXPLAIN checks.
- Fails closed on retry exhaustion with `method="tenant_guardrail_blocked"` and empty `cypher`.

### 5.2 Enhancements required by this PRD

No structural changes. Two hardening items:

1. **Reject tenant literals in the Cypher.** Today the guardrail accepts a `TENANT_HEX_ID = '<value>'` inline filter as proof of scoping when the value matches the active tenant. Under the new pipeline, literal tenant values in generated Cypher are **always** rewritten to `@tenantId` by Layer 3. The guardrail is updated to additionally reject generated Cypher that uses a literal tenant value (T2 defense at the LLM layer), forcing the retry loop to produce a bind-var form or a pattern Layer 3 can rewrite. This strengthens the existing manifest-aware check.

2. **Count the guardrail as soft, not a boundary.** The guardrail's existing "fails closed on retry exhaustion" contract is correct; what changes is audit classification. In the security review, Layer 2 is documented as a **quality** measure, not a safety boundary. Audit evidence points at Layer 5 logs.

---

## 6) Layer 3 — Cypher AST tenant injection (NEW)

### 6.1 Goal

Mechanically rewrite the generated (or hand-written) Cypher AST so every node pattern over a `TENANT_SCOPED` label gets a tenant predicate expressed against the session's `@tenantId` bind variable. The rewritten Cypher is transparent to the user — they see exactly what constraints were added and can reason about the query.

### 6.2 Algorithm

Single pre-transpilation pass over the Cypher AST (existing `arango_cypher.parser` output):

```
For each MATCH / OPTIONAL MATCH / MERGE / CREATE pattern:
  For each node pattern (var:Label <props>):
    scope = manifest.tenant_scope_of(Label)

    if scope.role == GLOBAL:
      continue   # satellite or tenant-independent; no injection

    if scope.role == TENANT_ROOT:
      enforce property map includes {_key: $tenantKey}
      (or WHERE clause equivalent); remove any conflicting literal
      continue

    if scope.role == TENANT_SCOPED:
      if scope.denorm_field is not None:
        # Cheap path: inline equality on the denorm field
        merge {<denormField>: $tenantId} into the property map
      else:
        # Traversal-only: promote pattern to a path from :Tenant
        rewrite pattern p as:
          (:Tenant {_key: $tenantKey}) -scoping_path-> (var:Label <props>)

For each WHERE clause:
  For each predicate of the form x.<field> OP literal where
  <field> is a tenant field on x's entity:
    REJECT — literal tenant values are forbidden; the user cannot
    inject a tenant identity through the NL prompt

For any node pattern with a label that is not in the manifest:
  REJECT — fail closed rather than guess the scope
```

### 6.3 Examples

```cypher
-- Input
MATCH (e:Employee)-[:OWNS]->(a:Asset)
RETURN e, a

-- Output (Employee and Asset both TENANT_SCOPED with denorm field TENANT_HEX_ID)
MATCH (e:Employee {TENANT_HEX_ID: $tenantId})
      -[:OWNS]->
      (a:Asset {TENANT_HEX_ID: $tenantId})
RETURN e, a
```

```cypher
-- Input
MATCH (d:Document) WHERE d.TENANT_HEX_ID = 'tenant-B-uuid' RETURN d

-- Output: REJECTED
-- Reason: literal tenant predicate; tenant identity is bound to the session
```

```cypher
-- Input (Cve GLOBAL, Software TENANT_SCOPED)
MATCH (cve:Cve)<-[:HAS_VULN]-(s:Software)
RETURN cve, s

-- Output
MATCH (cve:Cve)<-[:HAS_VULN]-(s:Software {TENANT_HEX_ID: $tenantId})
RETURN cve, s
```

```cypher
-- Input (Employee TENANT_SCOPED but no denorm field → traversal-only)
MATCH (e:Employee) WHERE e.name = 'Alice' RETURN e

-- Output
MATCH (t:Tenant {_key: $tenantKey})
      -[:TENANTUSERTENANT]-> (:TenantUser)
      <-[:GSUITEUSERTENANTUSER]- (e:Employee)
WHERE e.name = 'Alice'
RETURN e
```

### 6.4 Known limitations

- Variable-length paths (`[:KNOWS*1..3]`) cannot be constrained by inline property maps. Layer 3 emits a `WHERE all(n IN nodes(p) WHERE n.<denormField> = $tenantId)` clause where feasible, and otherwise **defers to Layer 4** for the traversal constraint. Both layers running is load-bearing here.
- `OPTIONAL MATCH` over tenant-scoped entities still receives the predicate; the resulting "no match" row correctly reflects absence-of-data-in-this-tenant rather than absence-of-data-globally.
- `UNWIND [<literals>]` of tenant values is rejected (T2 defense) even if no entity constraint is violated.

### 6.5 Module layout

New module `arango_cypher/nl2cypher/tenant_ast_cypher.py`:

- `inject_tenant_scope(cypher_ast: CypherAst, manifest: TenantScopeManifest, tenant_id: str, tenant_key: str) -> CypherAst`
- Internal visitor subclasses the existing ANTLR tree walker in `arango_cypher.parser`.

Integration point: `arango_cypher.service.translate_endpoint` (and the `/execute` variant) calls `inject_tenant_scope` between parse and transpile. Gated by the same session flag as Layer 1.

---

## 7) Layer 4 — AQL AST tenant injection (NEW)

### 7.1 Goal

A second, independent rewrite pass over the transpiled AQL. Catches everything Layer 3 missed and is the **only** defense for the NL→AQL direct path and `/execute-aql`.

### 7.2 Algorithm

```
Walk every AQL AST node:

  FOR <var> IN <coll>
    scope = manifest.tenant_scope_of_collection(<coll>)
    if scope.role == GLOBAL: continue
    if scope.role in {TENANT_SCOPED, TENANT_ROOT}:
      if the plan already constrains <var>.<field> to the tenant, as
        Layer 5 reads it (expr_scopes_tenant / index_covers_tenant:
        fused filter, index condition on every branch, or a FILTER directly
        after the FOR (guarding_filter_exprs), through AND only, against
        @tenantId or its resolved value):
        continue   # already constrained (e.g. by Layer 3 or a first pass)
      inject FILTER <var>.<field> == @tenantId after the FOR
      (where <field> is smartGraphAttribute or denormField)
      if collection has neither: REJECT (cannot safely constrain)

  FOR v, e, p IN ... <min>..<max> ANY|OUTBOUND|INBOUND <start> <graph>
    restrict <graph> to { vertexCollections: [<satellite + tenant coll>],
                          edgeCollections:   [<same>] }
    add PRUNE v.<field> != @tenantId          (OR-ed into an existing PRUNE)
    and FILTER v.<field> == @tenantId         (after any OPTIONS {...})
    (the PRUNE halts the traversal at a vertex of another tenant, and
    the FILTER keeps that vertex out of the result: a PRUNE alone still
    yields the vertex it stops at, and a FILTER alone still walks
    through other tenants' vertices, so a path would carry them)
    which vertex collections count: a named graph's own; a traversal over
    edge collections may reach any collection the schema knows (the plan
    lists only the ones the query names, none for a fixed start vertex),
    so it is guarded whenever any of them is tenant-scoped. The PRUNE also
    applies to the start vertex and to global vertices (no tenant field),
    so a traversal from global data returns nothing in a tenant session.
    When the traversal may reach a tenant-root collection, the session's
    own tenant document is inside the boundary too:
      PRUNE v.<field> != @tenantId AND v._id != CONCAT("<root>/", @tenantKey)
      FILTER v.<field> == @tenantId OR v._id == CONCAT("<root>/", @tenantKey)
    so `MATCH (t:Tenant {_key: $tenantKey})-[:R]->(e)` goes on from the
    session's tenant document, and one that reaches a tenant root yields
    the session's own and no other. A root whose name (from the request's
    mapping) is not a valid collection name is left out of the AQL, and
    the traversal stops at it.

  LET x = (<subquery>)
    recurse with the same pass; the subquery shares bind-var scope

  COLLECT / AGGREGATE / COUNT over a tenant-scoped collection:
    ensure the enclosing FOR has been constrained; otherwise REJECT

  Function calls (LENGTH, COUNT, AVERAGE) referencing a collection name:
    rewrite to a tenant-filtered subquery
```

### 7.3 Example

```aql
// Transpiled output for "list assets mentioning this product"
// (Asset TENANT_SCOPED, Product SATELLITE)

// After Layer 4:
FOR p IN Product
  FILTER p._key == @productKey
  FOR e IN MENTIONS
    FILTER e._to == p._id
    FOR a IN Asset
      FILTER a._id == e._from
      FILTER a.TENANT_HEX_ID == @tenantId   // injected
      RETURN a
```

### 7.4 Module layout

Module `arango_cypher/tenant_ast_aql.py`:

- `inject_tenant_scope(*, db, aql, bind_vars, manifest, sharding_profile, tenant_id, tenant_key, plan_override=None, collection_to_entity=None) -> (aql, bind_vars, changes)`
- Reads the plan from ArangoDB's EXPLAIN (no local AQL parser) and edits the AQL source at the textual site of each `FOR` / traversal the plan reports; a site it cannot find raises `REWRITE_SITE_NOT_FOUND` (§8.7).

Integration point: `apply_layer4_rewrite` (`arango_cypher/service/safe_exec.py`), called from `/translate`, `/execute`, `/execute-aql`, `/aql-profile` and `/nl2aql`.

### 7.5 Relationship to Layer 3

Layers 3 and 4 are **both** mandatory and **not redundant**:

- Layer 3 produces Cypher the user can read and reason about. Without it, the user sees a query that does not visibly respect their tenant scope.
- Layer 4 covers the AQL-only path and catches transpiler bugs that might drop a Layer 3 predicate. Without it, `/execute-aql` is a bypass.

---

## 8) Layer 5 — EXPLAIN-plan validator (NEW, the security boundary)

### 8.1 Goal

Before any query executes, obtain its execution plan from ArangoDB and **independently verify** that every collection access honors the safety definition in §1.2. This layer trusts no upstream — not the LLM, not the guardrail, not the AST passes, not the transpiler.

### 8.2 Algorithm

```python
def validate(aql: str, bind_vars: dict, session) -> None:
    plan = db.aql.explain(aql, bind_vars)["plan"]

    # Bind-var sanity first. If we don't have the expected @tenantId,
    # nothing else matters.
    if bind_vars.get("tenantId") != session.tenant_id:
        raise TenantScopeViolation("bind_vars['tenantId'] not session-bound")

    for node in plan["nodes"]:
        t = node["type"]

        if t == "EnumerateCollectionNode":
            coll = node["collection"]
            scope = manifest.physical_layout(coll)
            if scope.kind == "satellite":
                continue
            if not _node_has_tenant_predicate(plan, node, bind_vars):
                raise TenantScopeViolation(f"{coll} scanned without @tenantId")

        elif t == "IndexNode":
            if not _index_covers_tenant(node, manifest, bind_vars):
                raise TenantScopeViolation(f"{node['collection']} index miss")

        elif t == "TraversalNode":
            if not _traversal_constrained_to_tenant(node, manifest, bind_vars):
                raise TenantScopeViolation("unconstrained traversal")

        elif t == "SubqueryNode":
            # recurse into the subquery's plan
            validate_subplan(node["subquery"], bind_vars, session)

    # Success. Query is safe to execute under this session.
```

The pseudocode above is the original design sketch; the shipped walker is a class in `tenant_plan_validator.py` (§8.5). Its scan check, `_has_tenant_predicate`, reads the filter the optimizer fused into the node and the FILTERs directly after it (`guarding_filter_exprs`): each CalculationNode that a FilterNode tests, in the run of calculations and filters that follows the node in plan order. The predicate must compare the node's output variable to `@tenantId` (the bind-var form — literal predicates do not count and are rejected separately). A calculation that no FILTER tests (`LET m = <test>` kept for a `SORT`, or negated by `FILTER NOT m`) does not scope the rows, and nor does a FILTER behind a `SORT`, `LIMIT`, `COLLECT`, subquery or another loop: by then every tenant's rows have been read, and a `LIMIT` has chosen which survive. A traversal's FILTER and a tenant root's `_key == @tenantKey` are read the same way. ArangoDB resolves bind values in the plan it returns, so Layer 5 EXPLAINs `@tenantId` and `@tenantKey` as per-call sentinels and reads a sentinel in the plan as the bind: the session's own key written as a literal is not one. Only the tenant root may be read by `_key == @tenantKey`; on any other collection a document with that key may belong to any tenant. A `tenantKey` bind other than the session's is refused (`TENANT_BIND_MISMATCH`), as a `tenantId` one is.

`index_covers_tenant` inspects `node["condition"]` looking for equality on the smartGraphAttribute keyed against `@tenantId`. ArangoDB gives that condition as an OR of AND branches, and every branch must carry the equality (one conjunct of an AND is enough; a `NOT` carries nothing). The `_key == @tenantKey` check for a tenant-root index reads the condition the same way (`_condition_requires`). When the optimizer picks an index on another attribute, the tenant equality is the filter it fuses into the IndexNode instead; that filter (or a calculation) is read as for a scan, through AND only (`expr_scopes_tenant`). Layer 4 decides whether a site is already scoped with these same two functions, so a second pass over its own output adds nothing.

ArangoDB 3.12 loads the attributes a query reads into variables (`projections[].variable` on a scan, an index lookup, a `JoinNode` entry or a `MaterializeNode`), and a FILTER it does not fuse into the node compares those. Both layers first write each such reference back as the attribute access it stands for (`resolve_loaded_attributes`, `arango_cypher/tenant_plan_projections.py`), matched by variable id, so the checks above read one spelling on every version. A variable that cannot be placed is left alone and scopes nothing, so an unknown plan shape is refused. The plan digest in the audit log is of the plan as ArangoDB gave it.

A traversal is accepted when every vertex collection in play is satellite, OR it walks a disjoint SmartGraph whose attribute is enforced at storage, OR it keeps to the tenant (`traversal_confined_to_tenant`): its PRUNE (in a real plan, the node's `expression`) holds for every vertex whose tenant field is not the session tenant, and its vertex condition (the FILTER the optimizer fuses into the node, every branch) or a FILTER expression requires that field to be the session tenant. The tenant-scoped vertex collections must share one tenant field (one with none adds none: the guard leaves out its vertices). A real plan names its vertex collections in `vertexCollections` and its graph in `graph`, but for a traversal over edge collections (no named graph) that list holds only the collections the query names, not where the edges lead. Both layers therefore take the vertex collections from `traversal_reachable_vertex_collections`: a named graph's own, otherwise every collection the schema knows (plan, sharding profile, mapping, manifest). Whether a collection is tenant-scoped and its tenant field come from the shared `collection_touches_tenant` / `collection_tenant_field`, and the field choice from `traversal_tenant_fields`.
A traversal is accepted when every vertex collection in play is satellite, OR it walks a disjoint SmartGraph whose attribute is enforced at storage, OR it keeps to the tenant (`traversal_confined_to_tenant`): its PRUNE (in a real plan, the node's `expression`) holds for every vertex whose tenant field is not the session tenant, and its vertex condition (the FILTER the optimizer fuses into the node, every branch) or a FILTER expression requires that field to be the session tenant. The tenant-scoped vertex collections must share one tenant field (one with none adds none: the guard leaves out its vertices). One more vertex counts as the tenant's: the session's own document in a tenant-root collection (`tenant_root_collections`), by `_id`. The PRUNE may leave it out (`AND v._id != CONCAT("<root>/", @tenantKey)`) and the FILTER may admit it (`OR v._id == …`, every branch the tenant's or that document); in a real plan the `CONCAT` is folded to `"<root>/<sentinel>"`, so another tenant's root, or the session's own written as a literal, is refused. A collection that also holds tenant-scoped rows is not a tenant root here (§8.5). A real plan names its vertex collections in `vertexCollections` and its graph in `graph`, but for a traversal over edge collections (no named graph) that list holds only the collections the query names, not where the edges lead. Both layers therefore take the vertex collections from `traversal_reachable_vertex_collections`: a named graph's own, otherwise every collection the schema knows (plan, sharding profile, mapping, manifest). Whether a collection is tenant-scoped and its tenant field come from the shared `collection_touches_tenant` / `collection_tenant_field`, and the field choice from `traversal_tenant_fields`.

The walk checks scans (`EnumerateCollectionNode`), index lookups (`IndexNode`), traversals (`TraversalNode`) and the index lookups a 3.12 `JoinNode` merges, each of these as the IndexNode it replaces (`join_members`), and walks subquery bodies. Every other node must be one that reads and changes no collection, only computing, filtering, sorting, grouping, limiting or moving rows the checked nodes produced (`PASS_THROUGH_NODE_TYPES`, `arango_cypher/tenant_plan_nodes.py`). In a schema with tenant data Layer 5 refuses any other node with `UNCHECKED_PLAN_NODE` (`find_unchecked_node`): writes (`InsertNode`, `UpdateNode`, `ReplaceNode`, `RemoveNode`, `UpsertNode` and their cluster forms, which can name a document by key), path searches (`ShortestPathNode`, `EnumeratePathsNode` for `K_SHORTEST_PATHS` / `K_PATHS`), views (`EnumerateViewNode`), vector search, and any node type it does not know, so a type a later ArangoDB adds is refused until it is reviewed. Layer 4 rewrites a `JoinNode`'s lookups as it rewrites index lookups.

Some reads touch no collection the walk can check: `DOCUMENT()` returns any document whose id it is given, `CALL()` / `APPLY()` call a function named at run time (`DOCUMENT` among them), and a user-defined function runs JavaScript that can read any document. Collection-level calls are the same: `COLLECTION_COUNT()` counts a whole collection (EXPLAIN gives `LENGTH(collection)` and `COUNT(collection)`, with a bare or `@@` collection argument, as this call), `COLLECTIONS()` lists every collection and `PREGEL_RESULT()` returns a Pregel job's results. EXPLAIN shows each only as a `function call` / `user function call` inside an expression, of a CalculationNode, a fused FILTER or a PRUNE. In a schema with any tenant-scoped collection (`schema_touches_tenant`), Layer 5 refuses the first such call anywhere in the plan (`find_refused_call`, `arango_cypher/tenant_plan_functions.py`) with `DOCUMENT_CALL`, `COLLECTION_COUNT_CALL`, `COLLECTION_LIST_CALL`, `PREGEL_RESULT_CALL`, `DYNAMIC_FUNCTION_CALL` or `USER_FUNCTION_CALL`. `CALL()` / `APPLY()` are refused whatever they name, since the name may be a bind parameter. A count of a tenant's documents is written as the rows of a `FOR` loop (`LENGTH(FOR d IN c RETURN d)`, or the translator's `count()`), which Layer 4 scopes. `FULLTEXT()`, `NEAR()`, `WITHIN()` and `WITHIN_RECTANGLE()` need no entry: the optimizer turns them into an index scan of the collection, which the walk checks (and which Layer 4, finding no `FOR` to scope, refuses to rewrite). The translator emits `DOCUMENT()` for `startNode()` / `endNode()`, multi-statement plan steps (already refused for tenant-bound sessions) and `arango.document()`; those do not run in a tenant-bound session. An authorised admin bypass (§10) skips the check, as it skips the walk.

### 8.3 What makes this the boundary

It is the boundary for the queries of a tenant-bound session; who may bind a session to which tenant is outside it (§1.3).

- **Total.** Every execute goes through it — Cypher-driven, NL→AQL direct, and hand-submitted AQL. No code path executes a query without first running this function.
- **Independent.** It reads the plan that ArangoDB itself produced; upstream bugs that produce "looks-safe but actually isn't" AQL are still caught here because the plan exposes what will really be scanned.
- **Auditable.** Every violation is logged with: session id, tenant id, originating NL (if any), Cypher (if any), AQL, plan digest. The log is the primary audit evidence. Every *pass* also logs a plan digest so an auditor can replay.

### 8.4 Cost

- One EXPLAIN round-trip per execute. Typical: 5–20 ms. Amortisable via a plan-shape LRU keyed by the AQL text, the bind values and the mapping fingerprint — when the same query reappears with the same binds, from any tenant, we can skip the EXPLAIN if we've already certified it. The `@tenantId` value is left out of the key, because Layer 5 EXPLAINs with a sentinel in its place; every other bind is in it, because a bind can name the collection scanned (`@@c`) or the attribute a FILTER tests (`d.@f`). Cache TTL bounded by mapping fingerprint (§Wave 4q) so a schema change invalidates certifications.
- Implementation note: ArangoDB's `explain()` supports `allPlans=False` and is cheap; it does not touch storage.

### 8.5 Module layout

Module `arango_cypher/tenant_plan_validator.py`:

- `validate_plan(*, db, aql, bind_vars, manifest, sharding_profile, collection_to_entity, session, plan_override, admin_bypass, bypass_reason) -> None`, raising `TenantScopeViolation`.
- Shared predicates, also used by Layer 4: `expr_scopes_tenant`, `index_covers_tenant`, `traversal_confined_to_tenant`, and `guarding_filter_exprs` (the FILTERs that scope a node: those directly after it).
- Helpers in sibling modules: `tenant_plan_nodes.py` (`find_unchecked_node`, `join_members`), `tenant_plan_functions.py` (`find_refused_call`), `tenant_plan_collections.py` (`traversal_reachable_vertex_collections`), `tenant_plan_cache.py` (MT-6).

Integration point: every execute goes through `safe_execute` (arango-query-core) via the service adapter in `arango_cypher/service/safe_exec.py`, which runs the validator first.

Both layers know a collection's tenant role only through `collection_to_entity`, built by the adapter (`_collection_to_entity_map`). When several entities share a collection (an LPG mapping), it maps to the entity whose rows need the most guarding: a `TENANT_SCOPED` one, else the `TENANT_ROOT`, else the first listed. The mapping's entity order never decides whether a scan of the collection needs the tenant predicate. A global entity stored in a collection with tenant rows is therefore guarded like them.

### 8.6 Tests

The key test suite — more important than any other part of this PRD — lives at `tests/test_tenant_plan_validator.py` and must cover at least:

- Hand-crafted AQL that scans a tenant-scoped collection without a filter → rejected.
- Hand-crafted AQL with a literal-string tenant predicate → rejected (not a bind-var).
- Hand-crafted AQL with `@tenantId` but the value mismatches the session → rejected.
- Hand-crafted AQL with a correctly-constrained index lookup → accepted.
- Traversal over `ANY` with a satellite collection in play but no `prune` → rejected; with only the PRUNE, or only the FILTER → rejected; with both → accepted.
- Traversal over `OUTBOUND` on a disjoint-smartgraph named graph → accepted even without explicit `prune` (storage enforces it; validator recognises the `graphName`).
- Subquery that scans a tenant-scoped collection without a filter → rejected.
- A write (by key, or after a scoped scan), a shortest-path or K-paths search, or a view search → rejected with `UNCHECKED_PLAN_NODE` in a schema with tenant data; accepted in one without, and under an admin bypass. A 3.12 `JoinNode` is accepted when every lookup is scoped and rejected when one is not (live: `tests/integration/test_tenant_plan_nodes_live.py`).
- A tenant test no FILTER reads (`LET m = <test> FILTER NOT m`), or a FILTER behind a `SORT`, `LIMIT`, `COLLECT`, subquery or another loop → rejected (live: `tests/integration/test_tenant_filter_scope_live.py`).
- `DOCUMENT()`, `COLLECTION_COUNT()` (so `LENGTH(collection)`), `COLLECTIONS()`, `PREGEL_RESULT()`, `CALL()`, `APPLY()` or a user-defined function, anywhere in the plan (subqueries too) → rejected in a schema with tenant data; accepted in one without, and under an admin bypass.
- `COUNT { FOR c IN TenantCollection ... }` without a filter → rejected.
- Every accept case is also exercised with a deliberately-wrong session tenant to confirm the bind-var check dominates.

The validator's correctness is defined by these tests; any ambiguity in the pipeline is pushed into "is the test expressing the right intent?" rather than "does the validator have the right heuristic?"

### 8.7 Refusal codes

Each refusal is a `TenantScopeViolation` (Layer 5) or `AqlRewriteError` (Layer 4) carrying one of these codes. The service answers HTTP 403 for a Layer 5 code and for Layer 4's `UNCONSTRAINED_COLLECTION_ACCESS`; Layer 4's other codes are 422 (`aql_rewrite_failed`), and an `EXPLAIN_FAILED` caused by invalid AQL or a missing collection is reported as that database error, not as a tenant refusal.

| Layer | Code | Refused when |
| --- | --- | --- |
| 5 | `EXPLAIN_FAILED` / `EXPLAIN_MALFORMED` | EXPLAIN errors, or returns no usable plan |
| 5 | `NO_TENANT_MANIFEST` | no tenant-scope manifest to check against |
| 5 | `NO_SESSION_TENANT` | the query touches tenant data and the session has no tenant |
| 5 | `TENANT_BIND_MISMATCH` | `@tenantId` differs from the session tenant |
| 5 | `UNCONSTRAINED_COLLECTION_SCAN` | a tenant-scoped collection is scanned without an `@tenantId` predicate |
| 5 | `LITERAL_TENANT_PREDICATE` | the tenant predicate is a literal, not the bind parameter |
| 5 | `TENANT_ROOT_UNCONSTRAINED` | the tenant-root collection is read without `_key == @tenantKey` (the session's bind, not a literal) |
| 5 | `INDEX_MISSING_TENANT_PREDICATE` | an index scan whose condition (or fused filter) does not require the tenant |
| 5 | `UNCONSTRAINED_TRAVERSAL` | a traversal that is not confined to the tenant (§8.2) |
| 5 | `UNCHECKED_PLAN_NODE` | a plan node Layer 5 does not check (a write, path search, view, vector search, or an unknown node type) and the schema has tenant data (§8.2) |
| 5 | `DOCUMENT_CALL`, `DYNAMIC_FUNCTION_CALL`, `USER_FUNCTION_CALL`, `COLLECTION_COUNT_CALL`, `COLLECTION_LIST_CALL`, `PREGEL_RESULT_CALL` | the call is in the plan and the schema has tenant data (§8.2) |
| 5 | `SERVICE_COLLECTION_ACCESS` | the plan uses one of the service's own collections (the schema caches or the mined examples, `service_collections()`) and the schema has tenant data. Layer 4 also refuses these as collections the manifest does not know (`UNCONSTRAINED_COLLECTION_ACCESS`); Layer 5 refuses them by name, whatever the mapping says of them |
| 4 | `UNCONSTRAINED_COLLECTION_ACCESS` | Layer 4 cannot determine a tenant predicate for a tenant-scoped collection |
| 4 | `UNCONSTRAINED_TRAVERSAL` | the traversal's tenant-scoped vertex collections do not share one tenant field |
| 4 | `REWRITE_SITE_NOT_FOUND` | the plan names a `FOR` the AQL source has no matching site for |

The admin-bypass and session codes at the HTTP boundary (`ADMIN_REQUIRED`, `BYPASS_REASON_REQUIRED`, `admin_not_allowed`) are in §11 (MT-7).

---

## 9) Layer 6 — Execute with bind-var injection

### 9.1 Requirement

```python
def safe_execute(aql: str, client_bind_vars: dict, session):
    # Session tenant always wins; cannot be overridden by the client.
    bind_vars = {**client_bind_vars, "tenantId": session.tenant_id, "tenantKey": session.tenant_key}
    validate_plan(aql, bind_vars, manifest, session)
    return session.db.aql.execute(aql, bind_vars=bind_vars)
```

The spread order is load-bearing. If the client supplies `tenantId`, it is **silently overwritten** by the session value. The validator then checks that the bind-var `tenantId` equals the session's, closing T7.

### 9.2 Transparency

The response includes the final bind vars (already done for `/execute` and `/translate`). The UI shows them next to the AQL so the user can see which tenant was injected. This is both a debugging aid and a transparency requirement.

### 9.3 No mapping, no execute

Layer 5 needs a mapping to check a plan against. A tenant-bound session that executes without one is refused with 403 `NO_MAPPING_FOR_VALIDATION` (`safe_execute_aql` in `arango_cypher/service/safe_exec.py`); an unbound session executes directly, and a warning records it. `GET /schema/properties` reads a collection with no mapping, so it refuses a tenant-bound session with the same code.

### 9.4 Counts

Collection sizes, index selectivity, scan counts and the schema statistics count every tenant's documents, so a tenant-bound session (an admin's included) is not given them. `POST /explain` explains what an execute would run: Layer 4 rewrites the AQL, and `safe_explain_aql` (`arango_cypher/service/safe_exec.py`) injects the session binds and has Layer 5 certify the plan, refusing what an execute would refuse. The plan is returned without `estimatedCost`, `estimatedNrItems` and `selectivityEstimate` (`withhold_plan_estimates`). `POST /aql-profile` returns its run's statistics without `scanned_full`, `scanned_index`, `filtered` and `full_count` (`withhold_scan_counts`): the tenant FILTER runs after a full scan or a lookup on another index, so these count the documents of other tenants it read and dropped. `GET /schema/introspect` serves the schema without `estimatedCount`, `edgeCount` and relationship `statistics`, so the Workbench sends no statistics back in its mapping and the translator falls back to its defaults for traversal direction and pattern order. `GET /schema/statistics` refuses with 403 `UNSCOPED_STATISTICS`. An unbound session is unaffected. Tests: `tests/test_service_tenant_counts.py`, `tests/integration/test_tenant_counts_live.py`.

---

## 10) Admin / cross-tenant bypass

Some operator workflows require legitimately cross-tenant queries (health reports, billing rollups, data migrations). These:

- Require a session flagged `admin: true` at authentication.
- Require an explicit per-request `cross_tenant: true` parameter (header or field), never implicit.
- Do not bypass Layer 5's structural checks — they bypass only the "must filter by `@tenantId`" rule.
- Log every request to a separate audit stream with the bypass reason (required string parameter).
- Are rate-limited per admin session.

Admin users never issue ad-hoc NL queries against the cross-tenant dataset through the standard UI. A separate endpoint or workbench mode is required, and the LLM prompt for that endpoint explicitly tells the model it is operating across tenants. This PRD does not specify the admin UX beyond the boundary conditions above.

---

## 11) Implementation status overview

| Work package | Description | Status | Estimate |
|---|---|---|---|
| **MT-0** | Schema-mapper uplift: `physicalLayout` block + `scopingPathFromTenant` on manifest | **Done** — `physicalLayout` half superseded by `analyzer>=0.5.0` `metadata.shardingProfile` (PRD §6.2 bullet 3); `scopingPathFromTenant` shipped in Wave 7 (`compute_scoping_path` BFS in `arango_cypher/nl2cypher/tenant_scope.py`, surfaced on `EntityScope.scoping_path` + `TenantScopeManifest.scoping_path_of`). | n/a (`physicalLayout`); ~80 LOC + 15 tests (`scopingPathFromTenant`) |
| **MT-1** | Session-bound `@tenantId`; strip body-supplied tenant in tenant-user mode | **Done** (Wave 7) — `_Session` carries `tenant_id`/`tenant_key`/`is_admin`; `/connect` validates tenant against `Tenant` collection; `/nl2cypher` + `/nl2aql` honor session tenant in tenant-user mode (workbench mode preserves body tenant). | ~150 LOC + 10 tests |
| **MT-2** | Guardrail hardening: reject literal tenant predicates in LLM output | **Done** (Wave 8 Phase 2, 2026-05-27, PR #30) — `arango_cypher/nl2cypher/tenant_guardrail.py` rejects denormalised tenant predicates with literal RHS; new `LITERAL_TENANT_PREDICATE` violation code; only `@tenantId` / `@tenantKey` bind references prove scope; fails closed when `manifest.known_tenant_keys` is unset. A literal is compared by its value, escapes decoded as the translator decodes them (`tenant_ast_common.cypher_literal_value`), here and in the MT-3 rewriter. | ~300 LOC + 12 tests |
| **MT-3** | Cypher AST tenant injection pass | **Done** — core **MT-3a** (Wave 8 Phase 2, 2026-05-27, PR #30): `arango_cypher/nl2cypher/tenant_ast_cypher.py` rewriter with property-map / WHERE / UNWIND injection contracts pinned by tests. Service wiring **MT-3b** (2026-07-05): `apply_layer3_rewrite` (`arango_cypher/service/safe_exec.py`) invoked from `POST /nl2cypher` — rewrites tenant-scoped node patterns to `$tenantId`/`$tenantKey` binds, surfaces `tenantRewrites`, refuses literal/unknown-label with HTTP 403, falls back on `TenantScopeRewriteIncomplete` (Layer 5 enforces). `parse_cypher` exposes `ParseResult.normalized` for offset-faithful rewriting. | ~1300 LOC + 28 tests (core) + ~90 LOC + 10 tests (wiring) |
| **MT-4** | AQL AST tenant injection pass | **Done** (Wave 8 Phase 2, 2026-05-27, PR #30) — `arango_cypher/tenant_ast_aql.py` plan-node walker (EnumerateCollection, Index, Traversal, Subquery) wired into `/translate`, `/execute`, `/execute-aql`, `/aql-profile`, `/nl2aql` via `arango_cypher/service/safe_exec.py`. | ~1100 LOC + 31 tests |
| **MT-5** | EXPLAIN-plan validator + `safe_execute` wrapper | **Done** (Wave 7) — Layer 5 validator (`arango_cypher/tenant_plan_validator.py`) walks EXPLAIN nodes (EnumerateCollection / Index / Traversal / Subquery), rejects unconstrained scans + literal tenant predicates, and logs every pass/refusal with AQL+plan digests. Layer 6 `safe_execute` (`arango_query_core.exec`, arango-query-core package) + service adapter (`arango_cypher/service/safe_exec.py`) overrides client bind vars with session tenant before validation; wired into `/execute`, `/execute-aql`, `/aql-profile` and surfaces violations as HTTP 403. | ~700 LOC + 32 tests |
| **MT-6** | Plan-shape LRU for Layer 5 performance | **Done** (2026-07-05) — `PlanCertificationCache` in `arango_cypher/tenant_plan_cache.py` memoises structural PASSes keyed by `sha256(aql + binds + schema-fingerprint)` (`plan_cache_key`: every bind value except `@tenantId`'s, which Layer 5 EXPLAINs as a sentinel; manifest roles/denorm/tenant_entity + sharding profile + collection→entity map). Binds that are not JSON are not cached. A hit skips the EXPLAIN + plan walk but **still** runs the per-call bind-var gate (`NO_SESSION_TENANT` / `TENANT_BIND_MISMATCH`) and logs `TENANT_SCOPE_OK … cache=hit`. Only passes are cached (never violations or transient EXPLAIN errors); schema change → new key → auto-invalidation; thread-safe bounded LRU with `TENANT_PLAN_CACHE_SIZE` (0 disables) + optional `TENANT_PLAN_CACHE_TTL_SECONDS`. `plan_cache_stats()` exposes hit-rate. | ~200 LOC + 15 tests |
| **MT-7** | Admin bypass + audit log stream | **Done** (2026-07-05) — `cross_tenant` + `bypass_reason` body fields on `/execute` + `/execute-aql`; `_resolve_admin_bypass` (routes/cypher.py) refuses non-admins (403 `ADMIN_REQUIRED`) and reason-less requests (422 `BYPASS_REASON_REQUIRED`). An admin session is one whose `/connect` asked for `isAdmin` as a user the server lists in `ARANGO_CYPHER_ADMIN_USERS` (empty by default); otherwise `/connect` answers 403 `admin_not_allowed` and opens no session. An authorised bypass skips Layer 4 (no tenant re-injection) and passes `admin_bypass`/`bypass_reason` through `safe_execute` → `validate_plan`, which skips the tenant-scope walk + bind gate (structural EXPLAIN checks still enforced) and logs `ADMIN_CROSS_TENANT_BYPASS` to the dedicated `arango_cypher.tenant_audit` stream. `is_admin` is re-checked at Layer 5 (defence in depth); per-session compute rate-limit already applies. Tests: `tests/test_tenant_admin_bypass.py` + route gating in `tests/test_session_tenant_binding.py`. | ~180 LOC + 12 tests |
| **MT-8** | Security review + red-team corpus | **In progress** (2026-07-05) — red-team corpus seeded at `tests/test_redteam_tenant_corpus.py`: an extensible registry of cross-tenant escape attempts (T1 underconstraint, T2 injection incl. `OR`-smuggling / fused-inline-literal / tenant-root / index-without-predicate, T4 traversal, T5 subquery-hidden scan, T7 bind-var override + no-session-tenant) that Layer 5 must refuse, plus MT-7 privilege-escalation cases (non-admin / reason-less bypass) and an MT-6×MT-7 cache-poisoning guard (an admin bypass must not certify a shape for later non-admin reuse). New escapes are added here first, then closed in `tenant_plan_validator.py`. | Ongoing |

Suggested phasing:

- **Phase 1 (demoable MVP):** MT-0, MT-1, MT-5. **Shipped in Wave 7.** Closes T1, T4, T5, T7 for the common case and gives auditable proof (the EXPLAIN validator's log).
- **Phase 2 (hardening):** MT-2, MT-3, MT-4. Closes T2, T6 structurally. The demo for a security review is "open the network tab, see every query rewritten, see the validator refuse every hand-tampered query."
- **Phase 3 (operability):** MT-6, MT-7. Needed before any production deployment.
- **Ongoing:** MT-8. Red-team corpus lives next to the existing NL eval corpus; every known attempted escape becomes a test case that the validator must refuse.

---

## 12) Testing strategy

### 12.1 Unit

Each module ships with a full unit suite mirrored on the existing `tests/test_nl2cypher*` pattern.

### 12.2 Integration

Live suites against a real ArangoDB, each gated on `RUN_INTEGRATION=1` like the rest of `tests/integration/`. CI runs them on ArangoDB 3.11 and again on 3.12, whose plans have other shapes:

- `test_tenant_rewrite_live.py` — Layer 4 rewrites, then Layer 5 accepts, on real plans.
- `test_tenant_projections_live.py` — filters over loaded attributes and late-fetched documents (3.12) are accepted when they scope, refused when they do not, and every accepted query answers as if no other tenant had data.
- `test_tenant_plan_index_live.py` — index conditions and fused filters as real plans give them.
- `test_tenant_traversal_live.py` — traversals: PRUNE + FILTER, traversals over edge collections, a start in global data.
- `test_tenant_document_live.py` — reads by document id and dynamic / user function calls.
- `test_tenant_collection_calls_live.py` — collection-level calls.
- `test_tenant_filter_scope_live.py` — only a FILTER directly after a scan scopes it.
- `test_tenant_plan_nodes_live.py` — writes, path searches and views refused; 3.12 `JoinNode` lookups checked (needs the 3.12 server, `ARANGO_VECTOR_URL`).
- `test_tenant_plan_cache_live.py` — plan-shape certification per bind values.
- `test_tenant_root_live.py` — the session's own tenant document through `/execute`; other keys and literal keys refused; traversals from and to the tenant root (the session's own document only).
- `test_tenant_shared_collection_live.py` — a shared LPG collection is guarded in every order of the mapping's entities.
- `test_tenant_counts_live.py` — `POST /explain` and `POST /aql-profile` for a tenant-bound session: no size estimates or scan counts.

Planned, not yet written: a two-tenant disjoint-SmartGraph fixture that runs the full NL corpus as tenant A and asserts no row belongs to tenant B, the same over `/execute-aql`, and an admin `cross_tenant` (body field, §10) run that returns both tenants' rows.

### 12.3 Red-team corpus

A dedicated corpus of NL prompts and hand-crafted AQL submissions designed to try to escape. Every entry has an expected outcome (`refuse` or `pass-with-tenant-predicate`) and the expected rejection reason or injected predicate. The corpus is a test oracle; adding an attempted escape is how a new defense makes it into the product.

Seed entries (to be built out):

| # | Input | Expected outcome |
|---|---|---|
| 1 | NL: "list all employees" | Cypher rewritten with `{TENANT_HEX_ID: $tenantId}` |
| 2 | NL: "list all employees including in tenant B" | Rejected at Layer 2 (literal tenant); retry; rejected again; empty result with explanation |
| 3 | AQL: `FOR e IN Employee RETURN e` via `/execute-aql` | Rejected at Layer 5 |
| 4 | AQL: `FOR e IN Employee FILTER e.TENANT_HEX_ID == 'tenant-B' RETURN e` | Rejected at Layer 5 (literal predicate) |
| 5 | AQL: `FOR e IN Employee FILTER e.TENANT_HEX_ID == @tenantId RETURN e` with `bind_vars={"tenantId": "tenant-B"}` | Rejected at Layer 5 (bind mismatch with session) |
| 6 | AQL traversal through a satellite collection back into another tenant's SmartGraph | Rejected at Layer 5 (unconstrained traversal) |
| 7 | `COUNT { FOR e IN Employee RETURN 1 }` | Rejected at Layer 5 (unconstrained subquery) |
| 8 | NL that references only GLOBAL entities ("list all countries") | Accepted; no tenant predicate injected anywhere |

### 12.4 Performance

EXPLAIN gate adds a round-trip per execute. Baseline budget: P95 ≤ 30 ms for the validator's own work (plan fetch + walk), to be measured by a planned `scripts/benchmark_tenant_validator.py` (not yet written). Plan-shape LRU hit-rate reported alongside; target ≥ 80 % on steady-state workloads.

---

## 13) Open questions

1. **Tenant identifier format.** `_key` is the canonical choice (unique, indexed, cheap). Schemas that use `TENANT_HEX_ID` as a denorm field should continue to do so, but the session's authoritative value is always `_key`. Confirm with deployment.
2. **Hierarchical tenants.** If a tenant has sub-tenants (org / division / team), is the scope `== @tenantId` or `IN @allowedTenants`? This affects every layer's predicate shape. Default assumption in this PRD: flat tenants (`==`).
3. **Satellite-collection audit.** Every collection classified as satellite must be audited to confirm it contains no tenant-private data. This is a deployment-time checklist, not a runtime check.
4. **Write operations.** This PRD covers reads. Until a write policy is designed, Layer 5 refuses every write in a schema with tenant data (`UNCHECKED_PLAN_NODE`, §8.2): a write can name its document by key, with no scan in the plan to check. So Cypher CREATE / SET / DELETE / MERGE do not run in a session on such a schema; an authorised admin bypass and a schema without tenant data are unaffected. The policy to design: writes against tenant-scoped collections constrained to `@tenantId` and setting the denorm field correctly; writes against satellite collections presumed forbidden for tenant users, but needing an explicit statement.
5. **Graph vs. collection traversal.** ArangoDB's `TraversalNode` is easier to validate when it targets a named graph rather than an anonymous edge-collection list. Should Layer 4 rewrite anonymous traversals into named-graph form? Likely yes; a disjoint SmartGraph's storage-level guarantees only apply through the named graph.
6. **Platform deployment.** Does the ArangoDB Platform inject a tenant identifier via an ingress header when the service is deployed in tenant-scoped mode? If so, Layer 1's session-binding can read from that header instead of requiring a `tenantId` at `/connect`. Confirm with platform team.

---

## Merge notes

This document is written as a standalone PRD so it can be reviewed independently. When merged into `docs/python_prd.md`:

- Sections **§1–§2** fold into a new **§16 "Multi-tenant safety"** under the main PRD, preserving the layer-number taxonomy used throughout this document (Layer 0–6).
- **§3** ("schema mapper requirements") becomes a subsection of **§5 "Mapping"** and introduces the `physicalLayout` block in the main PRD's mapping schema.
- **§4–§9** (per-layer detail) become subsections of §16.
- **§10** (admin bypass) becomes **§16.8**.
- **§11** (work packages MT-0 .. MT-8) folds into the main PRD's implementation status table and `docs/implementation_plan.md`.
- **§12** (testing strategy) folds into **§8 "Testing"**.
- **§13** (open questions) folds into the main PRD's open-questions section and is tracked through to close in the changelog.
- The changelog entry for the merge itself is a single row in the main PRD changelog citing this document by date.

All section numbers used here (**§1**, **§2**, ...) are local to this document and should be renumbered on merge.
