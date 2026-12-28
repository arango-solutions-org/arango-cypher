# Deploying arango-cypher-py as a BYOC service

Deploys the FastAPI service plus the Cypher Workbench onto an ArangoDB platform
cluster via the **Arango Container Manager** manual-packaging path: a single
flat tarball onto a platform-provided Python base image. No OCI registry, no
`docker build`.

**Current:** 0.4.6-1 (tag v0.4.6) on `prod.demo.pilot.arango.ai`, database
`IAM`, deployed and verified 2026-12-26.

**First verified live on `prod.demo.pilot.arango.ai`**, 2026-09-28: package
`arango-cypher-py 0.2.0-2`, service `arango-user-defined-ddrnc`, database `AIM`,
at `/_service/uds/_db/AIM/arango-cypher-py/` — 38 routes, Workbench serving with
both assets, 44 sample queries.

> `AIM` was a typo for `IAM` in the operator's `.env`; that database does not
> exist on the cluster (the platform mounted the instance there anyway).
> Deploys now target `IAM`. `release --replace` resolves the running instance
> by name, so it removes the `AIM`-mounted one before deploying into `IAM`.

This path is ported from `arango-ontoextract`, whose
`docs/container-manager-deployment.md` is the fuller reference for the platform
itself; everything below is what differs for this package.

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│  Arango Container Manager pod (py12base + uv)                │
│                                                              │
│   ./entrypoint  (Python; line 1 is the literal `entrypoint`) │
│      ├─ uv pip install -e ".[service]"                       │
│      ├─ guard: loopback ARANGO_URL, missing analyzer         │
│      └─ exec uvicorn arango_cypher.service:app               │
│                                                              │
│   FastAPI app                                                │
│      ├─ /translate /execute /nl2cypher …  (API routes)       │
│      ├─ /frontend  → ui/dist   (AMP mount)                   │
│      └─ /ui        → ui/dist   (legacy mount)                │
└───────────────────────┬──────────────────────────────────────┘
                        │ python-arango
                        ▼
              ArangoDB cluster (remote — never in this pod)
```

## Quick start

Run these in a worktree of the tag you release, not in a checkout you work in:
`uv run --group deploy` re-syncs that checkout's environment to the deploy
group and drops the dev extras. The full procedure is in
[Releasing a tag from a git worktree](#releasing-a-tag-from-a-git-worktree).

```bash
# SERVICE_ROOT_PATH must name the database ARANGO_DB (in .env) deploys into.
SERVICE_ROOT_PATH=/_service/uds/_db/IAM/arango-cypher-py \
  bash scripts/package-byoc.sh                     # build the tarball
uv run --group deploy arango-byoc-deploy list       # what already exists
uv run --group deploy arango-byoc-deploy release    # pre-flight, upload, swap, verify
uv run --group deploy arango-byoc-deploy list       # confirm one service is running
uv run --group deploy arango-byoc-deploy verify     # probe the public URL (signed in)
```

Deployment uses the shared [`arango-byoc-deploy`](https://github.com/ArthurKeen/arango-byoc-deploy)
tool, pinned in the `deploy` dependency group; this repo's settings live in
`[tool.arango-byoc]` in `pyproject.toml`. `release` replaces a running service
without asking (upload first, then delete and recreate): there is no
`--replace` flag any more.

**A release can leave nothing running.** The delete and the create are two
platform calls. On 2026-12-12 the release of 0.4.0-1 uploaded the package and
deleted the running 0.3.0-1 service, then printed no `created …` line and
stopped; `list` showed no service running. The package was already uploaded, so
`rollback --to 0.4.0-1` created the service fresh and verified it. So after every
`release`, run `list` and check that one service is running, and keep the
release's full output: mask secrets in it rather than filtering out whole lines,
or the line that names the failure goes too.

The 0.4.1-1 release on 2026-12-13 failed the same way, and its full output
named the cause: the create returned `HTTP 500 … ArangoPermissionToken
"arango-user-defined-arango-cypher-py-…-token" … exists and cannot be imported
into the current release: invalid ownership metadata`. The deleted service's
permission token was still there when the new install ran. Both times an
immediate `rollback --to <the uploaded build>` succeeded, so the platform clears
it within seconds; retry once at once, then after half a minute.

Credentials come from repo-root `.env` (`ARANGO_URL`, `ARANGO_USER`,
`ARANGO_PASSWORD`, `ARANGO_DB`). Nothing is written to disk and no credential is
printed. `.env` is gitignored and is **not** bundled by default.

## What ships in the tarball

| Path in archive | Why |
| --- | --- |
| `entrypoint` | platform entry; **must** be at the root |
| `arango_cypher/` | the package |
| `pyproject.toml`, `uv.lock` | dependency resolution at boot |
| `ui/dist/` | the Workbench; `arango_cypher/service/ui.py` resolves `<root>/ui/dist` |
| `tests/fixtures/datasets/*/query-corpus.yml` | `/sample-queries` reads these (see below) |
| `.env` | `ROOT_PATH` (from `SERVICE_ROOT_PATH`) and the two error-inbox settings when configured (below); the whole repo `.env` **only** with `PACKAGE_INCLUDE_ENV=1` — off by default |

Flags: `PACKAGE_INCLUDE_UI=0` (headless API), `PACKAGE_BUILD_UI=0` (bundle the
existing `ui/dist` without rebuilding), `PACKAGE_INCLUDE_SAMPLES=0`,
`PACKAGE_USE_TOPDIR=1` (nested layout), `PACKAGE_INCLUDE_ENV=1`,
`PACKAGE_INCLUDE_ISSUE_INBOX=0` (leave the error inbox out).

### Error inbox (automatic error reports)

The service files its own bugs, such as generated AQL that ArangoDB rejects or an
unexpected exception, as issues in the **private** repository
`arango-solutions-org/arango-cypher-inbox`. Each kind of error gets one issue;
repeats update its counts (occurrences, users, versions, first and last seen),
and a closed issue is reopened if its error comes back. The user's error message
says it was reported, with a reference. Mistakes in the user's own query,
missing permissions and database outages are not reported.

To turn it on:

1. Create a **fine-grained** GitHub token with resource owner
   `arango-solutions-org`, repository access **only**
   `arango-cypher-inbox`, and the permission **Issues: Read and write**
   (Metadata: read-only is added automatically). Nothing else.
2. Add to the repo-root `.env`, which is git-ignored:

   ```bash
   ARANGO_CYPHER_ISSUE_REPO=arango-solutions-org/arango-cypher-inbox
   ARANGO_CYPHER_ISSUE_TOKEN=<the token>
   ```

3. Package and release as usual. `package-byoc.sh` bakes these two settings, and
   nothing else from `.env`, into the bundle, and writes the tarball mode 600,
   because it now holds the token.

`GET /connect/platform/diagnostics` shows `error_inbox` (repository, issues
known, reports pending, the last GitHub error) and never the token.

## Platform behaviours that will bite

**Entrypoint detection.** The platform runs `python /project/<first
whitespace-separated word of the file named entrypoint>`. Line 1 must therefore
begin with the literal token `entrypoint` — a shebang, docstring, comment or
import there makes it try to execute `python /project/"""` and fail with a bare
"No entrypoint found". Both the packager and `arango-byoc-deploy preflight` assert
this, because discovering it costs a full upload/deploy cycle.

**Flat archive.** `entrypoint` at the tar root, not nested under a directory.

**macOS xattrs.** Apple metadata (`com.apple.provenance`, `com.apple.quarantine`)
leaks into PAX headers and makes some Linux extractors fail with `stream closed:
EOF`. The packager exports `COPYFILE_DISABLE=1` and runs `xattr -cr`; both are
no-ops on Linux.

**No `pip` in the base venv.** `py12base` venvs frequently ship without a `pip`
module, so the entrypoint prefers `uv pip install`, falling back to `ensurepip`.
Pin the binary with `UV_BINARY` if `PATH` is minimal.

**Base images are per-cluster.** The house standard `py13base` **does not exist**
on `prod.demo.pilot.arango.ai`, which offers only `node22base`, `py12base`,
`py12cugraph`, `py12torch`, `test`. This package supports 3.11/3.12, so
`py12base` is the default here.

**All deploy env values must be strings.** The platform decodes the `env` map as
protobuf `string->string`; a JSON boolean is rejected with `invalid value for
string field value: true`. Hence `has_ui: "true"`.

**There is no update endpoint.** An update is delete-then-deploy, which is what
`release` does (see above), so it never leaves two services on one instance
name.

**`DEPLOYED` does not mean serving.** The platform reports `DEPLOYED` as soon as
the pod launches, but the entrypoint then installs dependencies — roughly 45
seconds before the first 200. `verify` is the real check; expect 404s before it.

It also keeps reporting `DEPLOYED` after the pod has gone. On 2026-12-01 the
0.3.0-1 service and five other teams' services deployed earlier answered every
signed-in request with 503 `upstream connect error … remote connection failure`,
while the platform listed each as `DEPLOYED`, "Install complete". Redeploying the
same build (`rollback --to <the live build>`) brought ours back; nothing needs
rebuilding.

**Platform login: what the pod gets, and how to check it.** Users are signed in
by the platform, not by the app. The gateway forwards each request with the
user's JWT (`Authorization: bearer`), and the operator injects:

| Variable | What it is |
| --- | --- |
| `ARANGO_DEPLOYMENT_ENDPOINT` | the in-cluster coordinator URL |
| `ARANGO_DEPLOYMENT_CA` | the CA that signs that endpoint's certificate; verify TLS against it |
| `INTEGRATION_HTTP_ADDRESS_FULL` / `INTEGRATION_HTTP_ADDRESS` | the integration sidecar: `GET /_integration/authn/v1/identity` names a token's user, `POST /_integration/authn/v1/createToken` mints one for a named user (for work that outlives a request; never mint without a user, the sidecar defaults to root) |

`GET <mount>/connect/platform/diagnostics` reports what the pod received and
whether each piece works, never a token. To open it in a browser, sign in to
the platform at `https://<host>/ui/` first, in the same browser; without that
the gateway answers `{"message":"Unauthorized"}` before the request reaches
the app. Checked on prod.demo IAM (0.2.0-14): CA injected and verifying,
sidecar naming the user, minted token accepted.

Since about 2026-12-01 this applies to **every** path of a service on
prod.demo, `/health` and `/openapi.json` included: an unauthenticated `curl`
gets that 401 from the gateway, so a 401 alone says nothing about the service.
`arango-byoc-deploy verify` signs in with the `.env` credentials first, so its
probes pass. To check by hand, get a token from `POST <host>/_open/auth` with
those credentials and send it as `Authorization: bearer <token>`.

## Package-specific notes

**The `[service]` extra is mandatory.** `arango_cypher.service` calls
`_require_analyzer_unless_opted_out` at import, so a bundle without
`arangodb-schema-analyzer` cannot boot. The entrypoint installs `.[service]` and
fails with a named error if the analyzer is still missing. Override only with
`ARANGO_CYPHER_ALLOW_HEURISTIC=1`, accepting degraded mappings (PRD §7.1).

**`ROOT_PATH` is required, and its absence is near-invisible.** Bake it at
package time:

```bash
SERVICE_ROOT_PATH=/_service/uds/_db/<db>/<instance> bash scripts/package-byoc.sh
```

The platform's deploy `env` map carries platform metadata only — it does **not**
forward arbitrary application environment to the container, so passing
`ROOT_PATH` there is silently ignored (verified). The packager therefore writes
it into a minimal bundled `.env`, which the service loads at import
(`_load_dotenv_unless_disabled` in `arango_cypher/service/app.py`;
`ARANGO_CYPHER_NO_DOTENV=1` skips it). With `PACKAGE_INCLUDE_ENV=1` the packager
copies the repo `.env` in first and then writes `ROOT_PATH` and the error-inbox
settings, each replacing any line the repo `.env` had for the same key; the
tarball is then written mode 600.

Skip it and the Workbench still works — Vite's `base: "./"` makes its assets
prefix-relative — but `/docs` renders a Swagger page that requests
`/openapi.json` at the **cluster root** and so documents *ArangoDB's Core API*
instead of this service. A 200 on `/docs` is therefore not evidence that `/docs`
is correct; check which spec Swagger actually fetches.

**`/sample-queries` reads from `tests/`.** The handler
(`sample_queries` in `arango_cypher/service/routes/schema.py`) resolves
`<root>/tests/fixtures/datasets/*/query-corpus.yml`. Those files live under
`tests/` but are demo content, not test scaffolding — the first bring-up
returned `{"queries": []}` until the packager bundled them. 12K of YAML for 44
queries.

**No database lives in the pod.** The entrypoint refuses to start when
`ARANGO_URL`/`ARANGO_ENDPOINT` points at loopback, so the mistake is named at
boot rather than surfacing as a connection error on the first `/connect`.
Bypass for local repro with `ARANGO_CYPHER_ALLOW_LOOPBACK=1`.

## Environment variables

Set these in the Container Manager UI (preferred) or bundle a sanitized `.env`.

| Variable | Notes |
| --- | --- |
| `ARANGO_URL` / `ARANGO_ENDPOINT` | coordinator URL; both spellings accepted |
| `ARANGO_DB`, `ARANGO_USER`, `ARANGO_PASSWORD` | omit to make the Workbench connect interactively |
| `ARANGO_VERIFY_SSL` | TLS certificate check for the catalog sync (`scripts/catalog_sync.py`) and the live tests only; `false` turns it off for a self-signed server. Default `true`. The service's own connections always check certificates. |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENROUTER_API_KEY` | required for the NL → Cypher path only |
| `PORT`, `HOST`, `SERVICE_WORKERS` | uvicorn binding; the platform normally sets `PORT` |
| `ROOT_PATH` | only for absolute generated URLs — see above |
| `ARANGO_CYPHER_ALLOW_HEURISTIC` | start without the analyzer (degraded) |
| `ARANGO_CYPHER_ALLOW_LOOPBACK` | defeat the loopback guard (debug) |
| `ARANGO_CYPHER_SKIP_DEP_INSTALL` | skip the boot-time install for a pre-baked venv |
| `UV_BINARY` | pin `uv` when `PATH` is minimal |
| `ARANGO_CYPHER_ISSUE_REPO`, `ARANGO_CYPHER_ISSUE_TOKEN` | error inbox (above); both or neither |
| `ARANGO_CYPHER_ISSUE_FLUSH_S` | seconds between issue count updates (default 60) |
| `ARANGO_CYPHER_SCHEMA_RECHECK_S` | seconds between background rechecks of a served schema per database (default 300; 0 = off) |
| `ARANGO_CYPHER_PLATFORM_AUTH` | `auto` (default) uses the platform login when the operator injected its variables; `off` disables `/connect/platform` |
| `ARANGO_CYPHER_PLATFORM_CA_BUNDLE`, `ARANGO_CYPHER_PLATFORM_VERIFY_TLS` | TLS for the platform endpoint: another CA bundle, or `on`/`off` to override the default (the injected `ARANGO_DEPLOYMENT_CA`) |
| `ARANGO_CYPHER_SIDECAR_TOKEN_LIFETIME_S` | lifetime of a token minted through the sidecar (default 3600) |
| `ARANGO_CYPHER_NO_DOTENV` | `1` skips loading the bundled `.env` |
| `ARANGO_CYPHER_ADMIN_USERS` | comma-separated ArangoDB users whose `/connect` may ask for `isAdmin` (needed for `cross_tenant` queries); empty by default, so no session is an admin |

## Rollback

Packages are immutable per `(name, version)` and every upload keeps its build
number, so rolling back is redeploying an earlier one:

```bash
uv run --group deploy arango-byoc-deploy list              # see the build numbers
uv run --group deploy arango-byoc-deploy rollback --to 0.2.0-1
```

`delete` removes the running service and leaves the uploaded packages alone.
`rollback --to` the build that is already live restarts it, which is the fix
for a service that reports `DEPLOYED` but does not answer (above).

## Releasing a tag from a git worktree

Release a tag from a worktree of it rather than from a working checkout, so the
bundle holds exactly the tagged code:

```bash
git worktree add --detach ../cypher-release v0.4.0
cd ../cypher-release
ln -s <main checkout>/.env .env      # the tool reads only the repo-root .env
SERVICE_ROOT_PATH=/_service/uds/_db/IAM/arango-cypher-py bash scripts/package-byoc.sh
uv run --group deploy arango-byoc-deploy release
uv run --group deploy arango-byoc-deploy list
rm arango-cypher-byoc.tar.gz .env    # the tarball holds the error-inbox token
cd - && git worktree remove --force ../cypher-release
```

- Run `uv run --group deploy` in the worktree, never in a checkout you work
  in: `uv run` re-syncs that checkout's environment to the deploy group.
- Do **not** symlink `ui/node_modules` into the worktree. `package-byoc.sh` runs
  `npm ci`, which follows the link and empties the other checkout's
  `node_modules` (2026-11-24). Let the worktree install its own.

## Open item

An `arango-transpiler` package (1.0.0, 1.0.1) is already uploaded to
`prod.demo` from an earlier containerization effort, with no service running
from it. This path deliberately uses the `arango-cypher-py` name instead; decide
whether to retire the old package or adopt its name before any wider rollout.
