# Cypher Workbench UI

The browser workbench for arango-cypher-py: Cypher and AQL editors side by side,
natural-language questions, Explain/Profile, the schema and mapping, and results
as a table or a graph. It is a React + TypeScript single-page app built with Vite,
and it talks only to the arango-cypher-py HTTP service.

Feature overview: the
[Cypher Workbench UI section of the top-level README](../README.md#cypher-workbench-ui).

## Develop

Requires Node.js 20.19+ or 22.12+ (Vite 8).

```bash
# Terminal 1, from the repo root: the service on :8001, the port the dev proxy targets
./scripts/run_service.sh --port 8001 --reload

# Terminal 2
cd ui
npm install
npm run dev        # http://localhost:5173
```

The dev server forwards API paths to `http://localhost:8001`. The list of
forwarded paths is in [`vite.config.ts`](vite.config.ts): a new service route
the UI calls has to be added there too, or it fails only under `npm run dev`.

## Check and build

```bash
npm run lint       # ESLint
npm test           # Vitest (tests sit beside their source, e.g. src/api/client.test.ts)
npm run build      # tsc -b, then vite build into dist/
```

CI runs all three (the `ui` job in `.github/workflows/ci.yml`), so a lint
error or failing test blocks a PR.

The service serves `dist/` (see `arango_cypher/service/ui.py`). `dist/` is
gitignored, so rebuild after pulling UI changes; at startup the service logs a
`UI bundle is stale` warning when `dist/` is older than `src/`.

## Layout

| Path | What it holds |
| --- | --- |
| `src/App.tsx` | The app shell and page layout |
| `src/api/` | HTTP client (`client.ts`) and app state (`store.ts`) |
| `src/components/` | Editors, panels, dialogs, schema and result graphs |
| `src/lang/` | Cypher and AQL language support for CodeMirror (highlighting, completion, hover) |
| `src/theme/`, `src/palette.css` | Arango colour palette and light/dark themes |

Styling follows the Arango UI design rules in the repo's
[`AGENTS.md`](../AGENTS.md#arango-ui-design-rules).
