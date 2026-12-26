# Contributing to arango-cypher-py

## Contributor License Agreement

Contributions from outside Arango are welcome. Before we can accept a pull
request, you must have signed the applicable agreement:

- [Individual Contributor License Agreement](https://arango.ai/contributor-license)
- [Corporate Contributor License Agreement](https://arango.ai/corporate-cla), if
  you contribute on behalf of your employer

These are the same agreements as for ArangoDB itself. To sign, fill in and sign
the agreement, then email a scan of it as a PDF to
[cla@arangodb.com](mailto:cla@arangodb.com). The agreement itself lists the fax
and postal alternatives. Sign before you open the pull request, and mention in
the pull request that you have sent it. We cannot merge a pull request from a
contributor who has not signed.

## Development setup

```bash
git clone https://github.com/arango-solutions-org/arango-cypher.git
cd arango-cypher

python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

## Running tests

```bash
# Unit + golden tests (no database needed)
pytest -m "not integration and not tck"

# With coverage
pytest -m "not integration and not tck" --cov=arango_cypher

# Integration tests (requires ArangoDB)
docker compose up -d
RUN_INTEGRATION=1 pytest -m integration

# TCK harness (requires ArangoDB + explicit opt-in)
RUN_INTEGRATION=1 RUN_TCK=1 pytest -m tck
```

The default suite includes the TCK conformance ratchet
(`tests/tck/test_conformance_ratchet.py`). It fails when a scenario stops
passing, and also when a scenario starts passing without being recorded, so a
change that fixes TCK scenarios updates the ledger in the same PR:

```bash
./.venv/bin/python tests/tck/ledger.py --write
# and, for the live-execution ledger (needs the integration ArangoDB):
RUN_INTEGRATION=1 ./.venv/bin/python tests/tck/execution_ledger.py --write
```

## Code style

This project uses [Ruff](https://docs.astral.sh/ruff/) for linting and formatting.

```bash
ruff check .
ruff format --check .
mypy
```

CI runs all three. Configuration is in `pyproject.toml` under `[tool.ruff]` and
`[tool.mypy]`.

## Regenerating the ANTLR parser

If you modify `grammar/Cypher.g4`, regenerate the Python parser:

```bash
scripts/regen_antlr.sh
```

The script pins ANTLR 4.13.2 with `-visitor` and reproduces the committed files
byte for byte; it needs a Java runtime.

Do not hand-edit files in `arango_cypher/_antlr/`.

## Adding test cases

Translation test cases live in `tests/fixtures/cases/*.yml`. Each case has:

- `id` — unique identifier (e.g. `C070`)
- `name` — human-readable description
- `mapping_fixture` — a mapping name from `tests/fixtures/mappings/` (e.g. `pg`, `lpg`, `hybrid`, `movies_pg`)
- `extensions_enabled` — whether `arango.*` extensions are on
- `params` (optional) — query parameters
- `cypher` — the Cypher query
- `expected.aql` — the expected AQL output (or `null` if not yet implemented)
- `expected.bind_vars` — expected bind variables

Golden tests in `tests/test_translate_*_goldens.py` reference these cases by ID.
After a deliberate change to emitted AQL, `scripts/update_goldens.py` rewrites
only the `expected.aql` blocks of the cases you name.

## Project structure

- `arango_cypher/` — Cypher parser and translator
- `arango-query-core` (dependency, not in this repo) — shared types (AQL, mappings, errors, extensions) and the NL engine
- `grammar/` — openCypher ANTLR grammar
- `tests/` — unit, golden, integration, and TCK tests
- `docs/` — PRD and design documents
