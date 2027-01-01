# Cypher Capability Matrix

**Authoritative measurement:** `tests/tck/execution_ledger.tsv` (live execution, per
scenario; generated view: `tests/tck/COVERAGE_REPORT.md`)  
**Machine-readable declaration:** `arango_cypher/profile.py`, served at
`GET /cypher-profile`; `tests/test_profile.py` translates a query for each capability
and limit it declares  
**Last synchronized:** 2026-12-26, against the execution ledger of 2026-11-23

This matrix is the compatibility contract for documentation, API consumers,
and future protocol adapters. A supported item can still be conditional on a
resolvable `MappingBundle` and the physical Arango graph layout.

TCK figures are scenarios that pass on a live ArangoDB (expected rows, or the
expected error for a negative scenario) in harness mode, i.e. with the opt-in
`cypher_column_names` and `temporal_strings` options on; see
[`cypher_tck_conformance_plan.md`](./cypher_tck_conformance_plan.md).

| Capability | TCK evidence (live) | Other evidence | Status | Material limits |
| --- | --- | --- | --- | --- |
| `MATCH`, multiple match parts, directed/bounded variable length | `clauses/match` 372/381; `match-where` 34/34 | Movies/Northwind cross-validation: 34/34 passed on 2026-08-06 | Supported | The remaining `clauses/match` scenarios are listed in the conformance plan. |
| `OPTIONAL MATCH` | Included in `clauses/match`; `tests/test_translate_optional_match_rows.py` | `tests/integration/test_optional_match_live.py`; LDBC BI11 and IC5 (LPG) match the Neo4j oracle (2026-10-26) | Supported | Before 2026-10-26 it kept only the first match per row (`FIRST()`), and after `WITH` it dropped rows with no match. |
| Labels, relationship types, mapped properties | `expressions/graph` 60/61, `expressions/pattern` 50/50 | Golden fixtures + cross-validation; `tests/test_translate_property_fields.py`, goldens `property_fields.yml`; live (`tests/integration/test_property_fields_live.py`) | Supported | Requires an unambiguous mapping. A property stored under another field (`title` as `productName`) is read and written there; labels that disagree on the field are refused. A whole node or relationship (`RETURN n`, `properties(n)`, `keys(n)`) is the document as stored, and a map parameter written to an entity with renamed properties (`SET n += $m`) is refused (PRD §8.1, "Property fields"). |
| Label hierarchies (supertypes, e.g. `Message` ⊇ `Post`, `Comment`) | `tests/test_translate_supertypes_lpg.py`, `tests/test_translate_supertypes_pg.py` | `tests/integration/test_supertypes_pg_live.py`; LDBC matches the Neo4j oracle on 25 LPG and 23 PG operations (2026-10-27) | Supported | Needs the hierarchy in the mapping (`MULTI_LABEL` or `UNION`). Writes to a variable matched by a `UNION` supertype, and CREATE/MERGE by any supertype, are refused. |
| Typeless relationships | Targeted regression tests | No corpus-wide equivalence rate | Constrained | May require expensive edge-collection inference. |
| Multi-type relationship hop `[:A\|B]`, also variable-length | `tests/test_translate_multi_type_relationships_goldens.py` | `tests/integration/test_multi_type_relationships_live.py` | Supported | Types mapped in different styles or to different type-discriminated collections are refused, as are writes to such a relationship and a bare edge scan `MATCH ()-[r:A\|B]->()` (PRD §8.2). |
| `WHERE`, boolean, comparisons, null, strings | `boolean` 150/150, `null` 44/44, `string` 32/32, `comparison` 65/72 | Golden fixtures + `test_null_logic_live.py` | Supported | Comparisons, `IN`, string operators and `NOT` follow three-valued logic (PRD §8.2). |
| Lists, maps, literals, precedence | `list` 182/185, `map` 44/44, `literals` 131/131, `precedence` 104/104 | Golden fixtures | Supported | A few list edge cases remain. |
| `CASE`, arithmetic, type conversion | `conditional` 13/13, `mathematical` 6/6, `typeConversion` 47/47 | Golden fixtures; `CASE` live (`tests/integration/test_case_expr_live.py`) | Supported | `CASE` is emitted as nested ternaries, since AQL has no `CASE`; until 2026-10-27 it was emitted verbatim and failed on the server (ERR 1501). |
| `RETURN`, aliases, distinct, order, skip, limit | `return` 62/63, `return-orderby` 33/35, `return-skip-limit` 30/31 | Golden fixtures | Supported | Projection and ordering edge cases remain. |
| `WITH`, aggregation, star projection | `with` 29/29, `with-orderBy` 291/292, `with-skip-limit` 9/9, `with-where` 19/19, `aggregation` 35/35 | Golden fixtures | Supported | — |
| `UNWIND`, `UNION` | `unwind` 14/14, `union` 12/12 | Golden fixtures | Supported | — |
| `EXISTS {}` / `COUNT {}` pattern subqueries | `existentialSubqueries` 10/10 | Dedicated tests | Supported | Complex multi-`WITH`/non-count aggregation bodies reject clearly. |
| `CALL { … }` subqueries, `UNION` / `UNION ALL` bodies | LDBC BI4 | Golden fixtures; live (`tests/integration/test_call_subqueries_live.py`) | Supported | Writes in the body, `IN TRANSACTIONS`, and importing `WITH` beyond a variable list are refused. |
| List quantifiers `any`/`all`/`none`/`single` | `quantifier` 604/604 | `tests/test_translate_quantifiers.py`; `tests/integration/test_quantifiers_live.py` | Supported | Three-valued: a null predicate result is null, as in Cypher. |
| `reduce()` | Dedicated tests | — | Constrained | Numeric sum-fold only at run time; general folds reject. |
| `CREATE`, `MERGE`, `SET`, `REMOVE`, `DELETE`, `FOREACH` | `create` 78/78, `merge` 72/75, `set` 52/53, `remove` 33/33, `delete` 40/41 | Golden fixtures; TCK execution | Supported | A write that reads what the same query wrote runs as a multi-statement plan (below). |
| `WITH … SET/DELETE/REMOVE` | Dedicated write-tail tests | — | Supported | Requires a MATCH-bound document variable (computed WITH projections reject). |
| Multi-statement plans (`UNWIND … WITH … <write>`, writes that read their own writes) | Used by the TCK harness | `tests/test_plans.py`; `tests/integration/test_plans_live.py`, `test_execute_plan_live.py` | Supported | Through `translate_plan()` / `execute_plan()` (one stream transaction); `translate()` refuses such a query and names `translate_plan`. The service refuses a plan in a tenant-bound session (`MULTI_STATEMENT_TENANT_BOUND`). |
| `CALL` procedures | `clauses/call` 52/52 | `tests/test_procedures.py`, `tests/test_call_procedures.py`; `tests/integration/test_procedures_live.py` | Partial | Procedures registered with the translator (`register_procedure` / `register_table_procedure` in `arango_cypher/procedures.py`) run; Neo4j and APOC built-ins (`db.labels()` …) are refused. A call runs where it is written, among the MATCHes, UNWINDs and WITHs. `arango.*` opt-in extensions, `arango.search_text` among them, are not Neo4j procedure compatibility. |
| Temporal values/functions | `temporal` 989/1,004 (harness mode, `temporal_strings` on) | Golden fixtures; live (`tests/integration/test_temporal_live.py`, `test_temporal_strings_live.py`) | Partial | Constant temporal expressions are folded at translate time with Neo4j semantics. Over values read at run time, with default options: durations held in variables, adding durations, `duration.between()`, `time()`, time zones and selecting from another temporal value are not supported (PRD §8.4); `temporal_strings=True` covers accessors, arithmetic and ordering of stored temporal strings. |
| Named paths and path functions | `path` 5/7 | `tests/test_translate_named_paths_goldens.py`, `tests/test_self_loops_named_paths.py` | Supported | — |
| `shortestPath()` / `allShortestPaths()` | — | `tests/test_translate_shortest_path_goldens.py`; `tests/integration/test_shortest_path_live.py` | Constrained | `shortestPath()` needs both endpoints bound earlier in the query; `allShortestPaths()` is refused. |
| Parameters | Profile + TCK | Golden fixtures | Supported | Named (`$name`) and positional (`$0`, `$1`, bound as AQL `@0`, `@1`). |

## Evidence levels

- **Supported**: broad translation coverage plus focused regression or
  execution/cross-validation evidence.
- **Partial**: accepts a useful subset, but known valid Cypher forms remain
  unsupported or have unverified semantic edges.
- **Constrained**: intentionally narrow implementation with clear rejection
  outside the accepted shape.
- **Unsupported**: rejected at validation/translation; do not generate it
  without a fallback.

## Measurement contract

The four outcomes are intentionally separate:

1. **Parses** — accepted by the ANTLR grammar and parser normalizations.
2. **Translates** — generates AQL from the TCK's dynamic LPG mapping.
3. **Executes** — generated AQL runs against a live ArangoDB in the TCK
   harness.
4. **TCK assertion passed** — execution matches the TCK's declared
   result/error assertion. This is a specification-test proxy, not proof of
   semantic equivalence against a reference engine. For direct Neo4j
   comparison, use the separately marked `cross` suites.

Regenerate the per-scenario ledgers with:

```bash
./.venv/bin/python tests/tck/ledger.py --write                               # dry run
RUN_INTEGRATION=1 ./.venv/bin/python tests/tck/execution_ledger.py --write   # live execution
```

and the generated report with:

```bash
RUN_INTEGRATION=1 ./.venv/bin/python tests/tck/analyze_execution.py > tck-execution.json
./.venv/bin/python tests/tck/render_coverage_report.py --execution-json tck-execution.json --write
```
