# AGENTS.md — arango-cypher-py

Canonical instructions for AI coding agents (Cursor, Claude, Gemini, etc.) working
in this repo. This file consolidates the former `CLAUDE.md` and `GEMINI.md`.

## Identity

- PROJECT_ID: arango-cypher-py
- PROJECT_TYPE: service
- PRD_FILE: docs/PRD.md
- TECH_STACK: Python (ANTLR4 Cypher→AQL transpiler + FastAPI service), Vite/React/TS UI, ArangoDB

## Project overview

**arango-cypher-py** is a Python-native **NL → Cypher → AQL** stack for ArangoDB.
Two paths share one engine:

- **Cypher → AQL transpiler** — deterministic translation of openCypher to AQL
  across property-graph (PG), labeled-property-graph (LPG), and hybrid physical
  models. ANTLR4 parser + schema-aware emitter in `arango_cypher/`.
- **NL → Cypher pipeline** — an LLM generates *conceptual* Cypher; the transpiler
  converts it to AQL. The LLM never sees physical mapping details; the transpiler
  never uses an LLM. (`arango_cypher/nl2cypher/`.)

Key components: AQL core (the external `arango-query-core` package, imported as
`arango_query_core`), FastAPI HTTP service (`arango_cypher/service/`, app object
`arango_cypher.service:app`), Workbench UI (`ui/`, Vite/React/TS), CLI
(`arango_cypher/cli.py`).

## Source of truth

- **`docs/PRD.md`** is the single, consolidated PRD — the source of truth for what
  this system must do. All implementation must be traceable to it.
- Detailed records: `docs/python_prd.md` (full PRD + changelog),
  `docs/cypher_coverage_plan.md`, `docs/multitenant_prd.md`,
  `docs/implementation_plan.md`.
- If a requirement exists in code but not in `docs/PRD.md`, add it to the PRD.

## Build, run, test

Dependencies are managed with `uv` (CI matrix: Python 3.11 / 3.12; Node 20.19+ or 22.12+ for
the UI; ArangoDB 3.11+).

```bash
uv sync                                            # install all deps
python main.py                                     # run the service locally (uvicorn on $PORT, default 8000)
uvicorn arango_cypher.service:app --reload         # ...or directly
arango-cypher-py --help                            # CLI (console script; needs the cli, service or dev extra)
cd ui && npm install && npm run dev                # UI dev server (proxies to the service on :8001)
cd ui && npm run build                             # build the SPA (dist/ is gitignored)
```

Testing (markers in `pyproject.toml`):

```bash
pytest -m "not integration and not tck"            # fast unit + golden
docker compose up -d && RUN_INTEGRATION=1 pytest -m integration   # integration (Arango :28529)
docker compose --profile vector up -d arangodb-vector             # adds the vector search tests (Arango 3.12 :28532)
docker compose -f docker-compose.neo4j.yml -p arango_cypher_neo4j up -d
RUN_INTEGRATION=1 RUN_CROSS=1 pytest tests/integration/test_movies_crossvalidate.py   # Neo4j cross-val
RUN_NL2CYPHER_EVAL=1 pytest tests/test_nl2cypher_eval_gate.py     # NL eval (needs LLM key)
```

> The dev shell may inject `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` that block DB
> traffic. Use `scripts/run_service.sh` (it strips them) or unset them first.

## Conventions

- **Safety:** generated AQL must use bind parameters; never interpolate
  user-supplied strings.
- **Lint/format:** `ruff check .` and `ruff format .`. Strict type hints preferred.
- **Mapping styles:** PG (one collection per type), LPG (generic collections +
  type field), hybrid (a mix). The mapping is authoritative — never hardcode.
- **ANTLR regen:** if `grammar/Cypher.g4` changes, regenerate with
  `scripts/regen_antlr.sh` (ANTLR 4.13.2 with `-visitor`; needs a Java runtime),
  which reproduces the committed `arango_cypher/_antlr/` files byte for byte.
- **Golden tests:** new translation capabilities ship with fixture-based golden
  tests in `tests/fixtures/cases/`.
- Additional enforced rules live in `.cursor/rules/` (read-before-write,
  test-what-you-touch, verify-before-done, incremental-over-atomic,
  comprehensiveness-over-simplification, modularity, checkpoint-regularly).
- **Fix upstream, don't fork** (`.cursor/rules/fix-upstream-dont-fork.mdc`):
  a gap in a library we own — arango-query-core above all — is fixed or filed in
  that library, not worked around here. A workaround that cannot wait is marked
  `# upstream: <owner>/<repo>#<n> — remove when <condition>`
  (`tests/test_upstream_markers.py` checks the format) and removed in the pin
  bump that ships the fix.

## Key files

| Path | Purpose |
| --- | --- |
| `docs/PRD.md` | Consolidated PRD (source of truth) |
| `main.py` | Local service launcher (uvicorn) |
| `entrypoint` | What the BYOC platform runs (`scripts/package-byoc.sh`, `docs/byoc-deployment.md`) |
| `arango_cypher/api.py` | Public `translate()` / profile / validate APIs |
| `arango_cypher/_translate_v0/` | Cypher→AQL transpiler core |
| `arango_cypher/service/` | FastAPI app (`app.py`) and its routers (`routes/`) |
| `arango_cypher/nl2cypher/` | NL pipeline: Cypher seams for query-core's `NLQueryEngine`, entity resolution, tenant rewrites |
| `arango_cypher/tenant_plan_validator.py` | Multi-tenant Layer 5: EXPLAIN-plan validator |
| `arango-query-core` (dependency) | Shared AQL building blocks, `MappingResolver`, NL engine, LLM providers |
| `grammar/Cypher.g4` | openCypher ANTLR grammar |

## Optional: dark-factory drift mode

If the local `.claude/` skills are present, this project supports autonomous PRD
drift detection:

- `/pattern-search <problem>` before solving a non-trivial problem.
- `/pattern-save` after fixing a drift gap or finding a reusable technique.
- `/prd-sync` at the end of any session that touched implementation files.

Drift policy: a MISSING requirement is a bug (not a TODO); a TEST-ONLY requirement
(tested but not implemented) must be fixed; never mark a requirement IMPLEMENTED
without a `file:line` reference. Shared memory lives in ArangoDB via the
`arangodb-mcp` server (`shared_patterns`, `project_registry`, `drift_alerts`).


## Engineering rules

<!-- shared-engineering-rules -->
Shared across the Arango tooling estate. Agents that read `AGENTS.md` (Claude
Code, Codex) get these; Cursor reads `.cursor/rules/` instead, so where this repo
also has `.cursor/rules/*.mdc` covering the same ground, **both copies are
tracked — change a rule in both places.**

### Read before write
Match the codebase, don't fight it. Before writing anything, search for how it is
already done: existing patterns, utilities, similar types, endpoint shapes, test
helpers, error conventions. If a helper exists, call it — don't write a second
one. Reuse the established naming, file organisation, error handling and logging
style. Your job is to make the codebase *more* consistent, not less.

### Surface, don't guess
A wrong guess implemented is worse than an honest question asked. Try to resolve
uncertainty yourself first (codebase, docs, tests). If it is still unclear —
ambiguous requirements, several valid approaches, a breaking change, an
architectural choice, unclear scope — state what you understand, what is
unclear, and the options with trade-offs, then wait. Confidence is not a
substitute for the user's knowledge.

### Incremental over atomic
Small steps that individually work beat large steps that eventually work. Each
increment must be verifiable, reversible, reviewable in under five minutes, and
deployable on its own. At every checkpoint the tree must compile, pass tests and
be functional. Refactor by adding alongside, migrating callers one at a time,
then removing the old. Warning signs: more than ~5 files at once, an hour with no
commit, or a change you cannot describe in one sentence — slice smaller.

### Test what you touch
Changed code means changed behaviour, and behaviour needs a test. New function →
unit test. New endpoint → integration test. Bug fix → a regression test that
would have caught it. Refactor → existing tests must pass, and if they don't
cover the path, add coverage *first*. For every file you modify, check there is a
test file, that it covers what you changed, and that you actually ran it. Tests
must be deterministic, fast, isolated, clearly named, and assert behaviour rather
than absence of a crash. "I tested manually" and "I'll add tests later" are not
acceptable.

### Verify before claiming done
If you didn't run it, you didn't ship it. Before saying work is complete: build
it, test it, actually exercise the changed path, and look at the output. UI (in
`ui/`): `npm run build` (runs `tsc -b`, so it is also the type check), `lint`,
`test`. Backend: the test suite, `ruff`, `mypy`. Claiming "I've implemented X" without verifying X works is not a mistake,
it's a false statement.

### Comprehensiveness over simplification
This is production software; simplification is the enemy of completeness. Every
change must address error handling (no swallowed errors — every handler does
something, with messages saying what failed, with what input, and why), edge
cases (empty/nil, boundaries, invalid input, unicode, concurrency), configuration
rather than hardcoding for anything that could differ across environments, test
completeness, observability (structured logging, metrics, health), security
(validate at boundaries, no secrets in code or logs, authz checks), documentation,
UI states (loading / error / empty / success, plus accessibility), data integrity
(validation, constraints, transactions, idempotency) and performance (pagination,
caching, indexing). Never ship happy-path-only, empty catch blocks, magic numbers,
copy-paste divergence, or `console.log` debugging.

### Wiring over deletion
Unused code usually means a missing feature, not garbage. A linter warning about
an unused import, variable or parameter is a request to *finish the
implementation*, not to delete it. Do not delete "unused" code without proving it
is genuinely obsolete. An unused `ctx` gets passed down; an unused `err` gets
handled; an unused prop gets wired to rendering or logic; a `useEffect` missing
dependencies gets a stabilised dependency via `useCallback`/`useMemo` — never an
`eslint-disable`. Anything added in the previous turn is mandatory to use. A
passing lint check on a broken feature is a failure.

### Modularity and structure
Everything has a place. Size limits: source 1500 lines, tests 2000, config 500,
docs 1000 (exempt: the PRDs and plans named under "Source of truth",
`docs/ldbc_benchmark_plan.md`, the historical `docs/agent_prompts*.md`, and the
reference manuals in `docs/manuals/`) — past that, split. Split also when you cannot find things without
searching or the file holds unrelated concerns. Placement: shared types in the
core/types module, Python tests under `tests/` (not beside the module), UI tests
beside their component in `ui/src/` (`*.test.ts(x)`), configs in `configs/`,
scripts in `scripts/` — not the repo root. Each module should have one
responsibility, a minimal public API, hidden internals, and be independently
testable. A new developer should be able to find any file from what it does,
without searching.

### Mock fidelity
A test that passes against a wrong-signature mock is a test that didn't run.
Before mocking any production symbol, open the real declaration and read it; the
mock's constructor args, method signatures and field types must mirror the real
ones so a signature change breaks the test. Never infer a mock's shape from how
the test reads it, and never use `any` to make a mock "flexible" — that disables
the safety net. This rule exists because of a real bug: a mocked `ApiError` took
`(status, message)` while the real class takes `(status, body)`; every test was
internally consistent, CI was green, and the error-handling assertions proved
nothing. The UI's tests use vitest (`ui/`); in Python, the fakes in `tests/helpers/`
(for example `fake_arango.py`) must mirror python-arango's signatures.

### Checkpoint regularly
Commit early, push often; large uncommitted changesets are disasters waiting to
happen. Commit when a feature is complete, when tests pass, before a risky
refactor, before switching tasks, and before ending a session. One logical change
per commit — if you can't describe it in one line it's too big. Use scoped,
descriptive messages (`fix(curation): atomic reparent endpoint`), not "updates" or
"wip".

## Arango UI design rules

All interfaces must match the ArangoDB web platform (Agentic AI Suite, chat,
GraphRAG). Do not introduce shades outside these groups.

### Brand and hierarchy
Clean and professional with generous white space. Arango Green is the action
colour (primary buttons, links, checkmarks, active/selected states). Dark gray
text on white in content areas. The side menu is solid black with white icons and
labels. Red is for errors and deletions only, used sparingly.

### Typography
**Inter** globally — no decorative fonts. Headings semi-bold and clearly larger
than body text; body text regular. A simple monospace (e.g. Courier) for code,
technical blocks and inline variables.

### Colour

Greens — primary and actions:

| Name | Value | Usage |
| --- | --- | --- |
| Light green background | `#f4fef2` | Selected tabs, chips, pills |
| Arango green (main) | `#006532` | Primary buttons, checkmarks, links, active states |
| Dark green hover | `#005329` | Hover on primary green buttons |
| Brand green | `#007339` | Logo representations and charts |

Grays — text and layout:

| Name | Value | Usage |
| --- | --- | --- |
| Page background | `#ffffff` | Main content background |
| Light gray background | `#f8f8f8` | Panels, tables, code blocks |
| Borders | `#e5e5e5` | Subtle separators |
| Body text | `#282828` | Paragraphs, labels, standard text |
| Muted text | `#9a9a9a` | Helper text, hints, secondary info |

Interface specifics:

| Name | Value | Usage |
| --- | --- | --- |
| Error / delete | `#da1a20` | Error messages, destructive buttons |
| Left menu | `#000000` | Narrow sidebar background |
| Menu hover | white @ 15–20% opacity | Side-menu hover highlight |

### Brand assets
**Avocado icon** — the square mark only, used in the narrow left side menu or as
the app icon. **Full logo** — Avocado plus the "ArangoDB" wordmark in dark text,
only on white or pale pages.

### Screen patterns

**Home / AI Suite landing** — white or soft background image; title must read
exactly `"Arango Agentic AI Suite"`; clean cards with short feature descriptions
and prominent Arango Green `"Run"` buttons.

**Chat interfaces (GraphRAG, Ada, …)** — white chat canvas; text input bounded by
thin gray borders; Arango Green for send and success elements; responses rendered
as clean markdown with headings, bullets and light-gray code boxes.

**Forms and settings** — clean white background; readable dark-gray descriptive
labels above or beside inputs; a primary Arango Green confirm button alongside a
secondary gray cancel.

**Data visualisations and graphs** — light gray workspace canvas; Arango Green
accents for selected nodes and paths; nodes and text labels must stay legible
against the canvas.
