# openCypher TCK coverage

> Generated: 2026-12-26
> Command: `./.venv/bin/python tests/tck/render_coverage_report.py --write`

## Scope and limitations

Dry-run results measure parse and translation feasibility for the bundled TCK corpus.
When execution data is supplied, the report also records AQL execution and whether it
satisfies the TCK's declared result/error assertion. That assertion is not a direct
per-scenario Neo4j comparison; use the Neo4j cross-validation suites for that evidence.

A scenario that is expected by the TCK to fail counts as a correct rejection when the parser
or translator rejects it. The Core subset excludes only `clauses/call`, `expressions/temporal`; list quantifiers are included because they are substantially implemented.

## Four-outcome dashboard

| Population | Parses | Translates | Correctly rejects | Executes | TCK assertion passed (executed) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full (3861 scenarios) | 3839 (99.4%) | 3177 (82.3%) | 660 (17.1%) | 3176 (82.3%) | 3152 (81.6%) |
| Core (2805 scenarios) | 2784 (99.3%) | 2152 (76.7%) | 644 (23.0%) | 2151 (76.7%) | 2127 (75.8%) |

The headline dry-run passability (translation or correct rejection) is **3837 / 3861 (99.4%)** for Full and **2796 / 2805 (99.7%)** for Core.

## Category breakdown

| Category | Parseable | Translates | Correct rejections | Passable | Rate |
| --- | ---: | ---: | ---: | ---: | ---: |
| `clauses/call` (out of Core) | 51 / 52 | 36 / 52 | 16 / 52 | 52 / 52 | 100.0% |
| `clauses/create` | 78 / 78 | 65 / 78 | 13 / 78 | 78 / 78 | 100.0% |
| `clauses/delete` | 41 / 41 | 37 / 41 | 4 / 41 | 41 / 41 | 100.0% |
| `clauses/match` | 379 / 381 | 139 / 381 | 241 / 381 | 380 / 381 | 99.7% |
| `clauses/match-where` | 34 / 34 | 32 / 34 | 2 / 34 | 34 / 34 | 100.0% |
| `clauses/merge` | 75 / 75 | 62 / 75 | 13 / 75 | 75 / 75 | 100.0% |
| `clauses/remove` | 33 / 33 | 33 / 33 | 0 / 33 | 33 / 33 | 100.0% |
| `clauses/return` | 63 / 63 | 56 / 63 | 7 / 63 | 63 / 63 | 100.0% |
| `clauses/return-orderby` | 35 / 35 | 32 / 35 | 3 / 35 | 35 / 35 | 100.0% |
| `clauses/return-skip-limit` | 31 / 31 | 17 / 31 | 13 / 31 | 30 / 31 | 96.8% |
| `clauses/set` | 53 / 53 | 53 / 53 | 0 / 53 | 53 / 53 | 100.0% |
| `clauses/union` | 12 / 12 | 8 / 12 | 4 / 12 | 12 / 12 | 100.0% |
| `clauses/unwind` | 14 / 14 | 14 / 14 | 0 / 14 | 14 / 14 | 100.0% |
| `clauses/with` | 29 / 29 | 25 / 29 | 4 / 29 | 29 / 29 | 100.0% |
| `clauses/with-orderBy` | 292 / 292 | 223 / 292 | 69 / 292 | 292 / 292 | 100.0% |
| `clauses/with-skip-limit` | 9 / 9 | 9 / 9 | 0 / 9 | 9 / 9 | 100.0% |
| `clauses/with-where` | 19 / 19 | 19 / 19 | 0 / 19 | 19 / 19 | 100.0% |
| `expressions/aggregation` | 35 / 35 | 35 / 35 | 0 / 35 | 35 / 35 | 100.0% |
| `expressions/boolean` | 150 / 150 | 32 / 150 | 118 / 150 | 150 / 150 | 100.0% |
| `expressions/comparison` | 72 / 72 | 69 / 72 | 0 / 72 | 69 / 72 | 95.8% |
| `expressions/conditional` | 13 / 13 | 13 / 13 | 0 / 13 | 13 / 13 | 100.0% |
| `expressions/existentialSubqueries` | 9 / 10 | 9 / 10 | 1 / 10 | 10 / 10 | 100.0% |
| `expressions/graph` | 61 / 61 | 44 / 61 | 17 / 61 | 61 / 61 | 100.0% |
| `expressions/list` | 185 / 185 | 133 / 185 | 50 / 185 | 183 / 185 | 98.9% |
| `expressions/literals` | 114 / 131 | 107 / 131 | 24 / 131 | 131 / 131 | 100.0% |
| `expressions/map` | 44 / 44 | 38 / 44 | 6 / 44 | 44 / 44 | 100.0% |
| `expressions/mathematical` | 5 / 6 | 5 / 6 | 1 / 6 | 6 / 6 | 100.0% |
| `expressions/null` | 44 / 44 | 44 / 44 | 0 / 44 | 44 / 44 | 100.0% |
| `expressions/path` | 7 / 7 | 3 / 7 | 2 / 7 | 5 / 7 | 71.4% |
| `expressions/pattern` | 50 / 50 | 32 / 50 | 18 / 50 | 50 / 50 | 100.0% |
| `expressions/precedence` | 104 / 104 | 104 / 104 | 0 / 104 | 104 / 104 | 100.0% |
| `expressions/quantifier` | 604 / 604 | 592 / 604 | 12 / 604 | 604 / 604 | 100.0% |
| `expressions/string` | 32 / 32 | 32 / 32 | 0 / 32 | 32 / 32 | 100.0% |
| `expressions/temporal` (out of Core) | 1004 / 1004 | 989 / 1004 | 0 / 1004 | 989 / 1004 | 98.5% |
| `expressions/typeConversion` | 47 / 47 | 25 / 47 | 22 / 47 | 47 / 47 | 100.0% |
| `useCases/countingSubgraphMatches` | 11 / 11 | 11 / 11 | 0 / 11 | 11 / 11 | 100.0% |

## Top dry-run blockers

| Count | Failure reason |
| ---: | --- |
| 20 | `MATCH is required before WITH in v0 subset` |
| 2 | `MATCH after WITH before SET/DELETE/REMOVE is not supported` |
| 1 | `SKIP with a value computed at run time (((((RAND() == null) ` |
| 1 | `Shared relationship variables across pattern parts not suppo` |

## Harness exclusions

| Count | Reason |
| ---: | --- |
| 0 | none: the harness measures every scenario |

## Reproduce

```bash
# Translation-only metrics and checked-in report
./.venv/bin/python tests/tck/analyze_coverage.py
./.venv/bin/python tests/tck/render_coverage_report.py --write

# Execution + TCK assertion outcomes (requires ArangoDB)
RUN_INTEGRATION=1 ./.venv/bin/python tests/tck/analyze_execution.py > tck-execution.json
./.venv/bin/python tests/tck/render_coverage_report.py --execution-json tck-execution.json --write

# Reference-engine comparison for fixture corpora (requires ArangoDB + Neo4j)
RUN_INTEGRATION=1 RUN_CROSS=1 pytest -m cross
```
