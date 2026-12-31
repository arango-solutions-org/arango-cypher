"""Schema introspection / mapping cache endpoints + ``/sample-queries``."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from arango.database import StandardDatabase
from arango_query_core import MappingBundle, MappingResolver, mapping_hash
from fastapi import Depends, HTTPException, Query

from ..._arango_sync import bind, sync
from ...schema_acquire import normalize_warnings as _normalize_warnings
from ..app import app
from ..mapping import _mapping_from_dict
from ..models import CreateIndexRequest, TranslateRequest
from ..observability import log_endpoint_timing
from ..security import (
    _COLLECTION_NAME_RE,
    _check_compute_rate_limit,
    _get_session,
    _Session,
    _translate_errors,
    background_database,
)

_log = logging.getLogger("arango_cypher.service")

#: Seconds between background rechecks of a served schema, per database and
#: graph (``ARANGO_CYPHER_SCHEMA_RECHECK_S``; 0 turns rechecks off).
_DEFAULT_RECHECK_S = 300.0
_last_recheck: dict[tuple[str, str], float] = {}
_recheck_lock = threading.Lock()


def _recheck_interval_s() -> float:
    raw = os.environ.get("ARANGO_CYPHER_SCHEMA_RECHECK_S", "").strip()
    if not raw:
        return _DEFAULT_RECHECK_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        _log.warning("ARANGO_CYPHER_SCHEMA_RECHECK_S=%r is not a number; using %ss", raw, _DEFAULT_RECHECK_S)
        return _DEFAULT_RECHECK_S


def _note_fresh(db: Any, graph_name: str | None) -> None:
    """Record that this schema was just analyzed (no recheck needed yet)."""
    from ...catalog.warm import warm_scope

    with _recheck_lock:
        _last_recheck[(warm_scope(db), graph_name or "")] = time.monotonic()


def _maybe_recheck(session: _Session, graph_name: str | None) -> bool:
    """Start a background recheck of the served (cached) schema when one is due;
    return whether a recheck is running for it.

    ``/schema/introspect`` serves the cached schema without looking at the
    database, and on BYOC no catalog process re-analyzes it, so a database
    that changed kept its old schema until someone clicked Refresh schema. A
    recheck compares the live fingerprints in the background (never on the
    request path: on a large database they cost seconds) and re-analyzes only
    if the shape changed. It runs on the first serve after a restart, then at
    most every ``ARANGO_CYPHER_SCHEMA_RECHECK_S`` seconds per database.
    """
    from ...catalog.warm import is_warming, schedule_warm, warm_scope

    scope = warm_scope(session.db)
    if is_warming(scope, graph_name):
        return True
    interval = _recheck_interval_s()
    if interval <= 0:
        return False
    key = (scope, graph_name or "")
    now = time.monotonic()
    with _recheck_lock:
        last = _last_recheck.get(key)
        if last is not None and now - last < interval:
            return False
        _last_recheck[key] = now
    return schedule_warm(background_database(session), graph_name, force=False)


def _schedule_session_warm(session: _Session, graph_name: str | None) -> bool:
    """Start the background schema warm for this session's database, as its user.

    The UI polls while the schema is pending, so a token for the background
    work (:func:`background_database`) is minted only when a warm will start.
    """
    from ...catalog.warm import is_warming, schedule_warm

    if is_warming(session.db, graph_name):
        return False
    return schedule_warm(background_database(session), graph_name)


def _sample_properties(
    db: StandardDatabase, collection_name: str, sample_size: int = 100
) -> dict[str, dict[str, Any]]:
    """Sample documents from a collection and infer property names and types."""
    try:
        cursor = db.aql.execute(
            "FOR doc IN @@col LIMIT @n RETURN doc",
            bind_vars=bind({"@col": collection_name, "n": sample_size}),
        )
        docs = list(sync(cursor))
    except Exception:
        return {}

    if not docs:
        return {}

    field_types: dict[str, dict[str, int]] = {}
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        for key, val in doc.items():
            if key.startswith("_"):
                continue
            if key not in field_types:
                field_types[key] = {}
            t = _infer_type(val)
            field_types[key][t] = field_types[key].get(t, 0) + 1

    result: dict[str, dict[str, Any]] = {}
    for name, types in field_types.items():
        dominant = max(types, key=types.get)  # type: ignore[arg-type]
        result[name] = {
            "field": name,
            "type": dominant,
            "required": len([d for d in docs if isinstance(d, dict) and name in d]) == len(docs),
        }
    return result


def _infer_type(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, bool):
        return "boolean"
    if isinstance(val, int | float):
        return "number"
    if isinstance(val, str):
        return "string"
    if isinstance(val, list):
        return "array"
    if isinstance(val, dict):
        return "object"
    return "string"


def _infer_edge_endpoints(
    db: StandardDatabase,
    edge_collection: str,
    limit: int = 20,
) -> tuple[str | None, str | None]:
    """Sample _from/_to in an edge collection to determine which document collections it connects."""
    try:
        cursor = db.aql.execute(
            "FOR e IN @@col LIMIT @n RETURN { f: e._from, t: e._to }",
            bind_vars=bind({"@col": edge_collection, "n": limit}),
        )
        from_cols: set[str] = set()
        to_cols: set[str] = set()
        for doc in sync(cursor):
            f, t = doc.get("f", ""), doc.get("t", "")
            if "/" in f:
                from_cols.add(f.split("/", 1)[0])
            if "/" in t:
                to_cols.add(t.split("/", 1)[0])
        domain = sorted(from_cols)[0] if len(from_cols) == 1 else None
        range_ = sorted(to_cols)[0] if len(to_cols) == 1 else None
        return domain, range_
    except Exception:
        return None, None


def _tenant_bound(session: _Session) -> bool:
    return getattr(session, "tenant_id", None) is not None


def _tenant_session_refusal(code: str, message: str) -> HTTPException:
    """The 403 a schema route gives a tenant-bound session it cannot scope."""
    return HTTPException(
        status_code=403,
        detail={"error": "tenant_scope_violation", "code": code, "message": message},
    )


def _withhold_counts(summary: dict[str, Any]) -> dict[str, Any]:
    """Drop the document and edge counts from a schema summary, in place.

    The counts come from whole collections, so in a tenant-bound session they
    would give away how much data the other tenants hold.
    """
    for ent in summary.get("entities") or []:
        ent.pop("estimatedCount", None)
    for rel in summary.get("relationships") or []:
        rel.pop("edgeCount", None)
        rel.pop("statistics", None)
    return summary


def _summarize_bundle(db: StandardDatabase, bundle: Any) -> dict[str, Any]:
    """Build the introspect summary (entities/relationships) from a bundle.

    For PG schemas the analyzer may leave a relationship's domain/range blank;
    we backfill those by sampling ``_from``/``_to`` on the edge collection.
    """
    resolver = MappingResolver(bundle)
    result = resolver.schema_summary()

    # Map each physical collection to the entity label(s) it carries. A
    # type-discriminated collection (the GraphRAG shape) carries MANY labels, in
    # which case the physical _from/_to collection is ambiguous and must not be
    # used to backfill a relationship's endpoint — doing so collapses every
    # relationship onto one arbitrary label. Correct per-type endpoints come
    # from the bundle's _fromType/_toType normalization upstream.
    col_labels: dict[str, set[str]] = {}
    for ent in result.get("entities", []):
        col_labels.setdefault(ent.get("collection", ""), set()).add(ent.get("label", ""))

    def _sole_label(col: str) -> str | None:
        labels = col_labels.get(col)
        if labels and len(labels) == 1:
            return next(iter(labels))
        return None

    for rel in result.get("relationships", []):
        if rel.get("domain") and rel.get("range"):
            continue
        edge_col = rel.get("edgeCollection", "")
        if not edge_col:
            continue
        from_col, to_col = _infer_edge_endpoints(db, edge_col)
        if from_col and not rel.get("domain"):
            lbl = _sole_label(from_col)
            if lbl:
                rel["domain"] = lbl
        if to_col and not rel.get("range"):
            lbl = _sole_label(to_col)
            if lbl:
                rel["range"] = lbl

    # Normalized on read too: bundles cached before normalization still hold
    # the analyzer's plain-string warnings.
    result["warnings"] = _normalize_warnings((bundle.metadata or {}).get("warnings"))
    return result


@app.get("/schema/introspect")
def schema_introspect(
    sample: int = 50,
    force: bool = False,
    _: None = Depends(_check_compute_rate_limit),
    session: _Session = Depends(_get_session),
):
    """Serve the analyzed schema for the connected database from the catalog.

    Catalog model (PRD §"Schema catalog sidecar"): schema analysis is performed
    out of band by the sidecar (:mod:`arango_cypher.catalog`) and persisted to
    the shared cache. This endpoint is **read-only by default** — it returns
    whatever the catalog holds without ever running the analyzer or a fingerprint
    walk on the request path, so it responds in milliseconds instead of blocking
    for tens of seconds.

    Responses carry a ``status``:

    * ``"ready"`` — a mapping was served (``entities`` / ``relationships``
      populated).
    * ``"pending"`` — the database has not been analyzed yet; an out-of-band
      warm has been kicked off and the client should retry shortly. Returned
      with empty ``entities`` / ``relationships`` so the UI can show a
      "preparing schema" state instead of an error.

    Pass ``force=true`` ("Refresh schema" / "Analyze now") to rebuild
    synchronously, bypassing the catalog. This is the opt-in slow path for power
    users who need an immediate refresh.
    """
    t0 = time.perf_counter()
    db = session.db
    graph_name = getattr(session, "graph_name", None)
    from ...schema_acquire import get_mapping as _get_mapping
    from ...schema_acquire import read_cached_mapping as _read_cached

    bundle: MappingBundle | None
    rechecking = False
    if force:
        bundle = _get_mapping(db, force_refresh=True, graph_name=graph_name)
        _note_fresh(db, graph_name)
    else:
        bundle = _read_cached(db, graph_name=graph_name)
        if bundle is not None:
            rechecking = _maybe_recheck(session, graph_name)

    if bundle is None:
        # True catalog miss: the sidecar has not analyzed this database yet.
        # Kick off a one-shot background warm (deduped per database+graph) using
        # the live session handle so an interactively-connected database that
        # was never registered in the sidecar self-heals — the client's retry
        # then finds a populated cache. We still return immediately; the
        # expensive analyzer never runs on the request path.
        warming = _schedule_session_warm(session, graph_name)
        log_endpoint_timing(
            "/schema/introspect",
            round((time.perf_counter() - t0) * 1000, 1),
            force=force,
            status="pending",
            warming=warming,
        )
        return {
            "status": "pending",
            "warming": warming,
            "entities": [],
            "relationships": [],
            "warnings": [
                {
                    "code": "SCHEMA_PENDING",
                    "severity": "info",
                    "message": (
                        "Schema for this database is being analyzed in the "
                        "background — retry in a moment, or use "
                        '"Refresh schema" to analyze it now.'
                        if warming
                        else (
                            "Schema for this database has not been analyzed "
                            "yet. The catalog sidecar will populate it shortly "
                            '— retry in a moment, or use "Refresh schema" to '
                            "analyze it now."
                        )
                    ),
                }
            ],
        }

    result = _summarize_bundle(db, bundle)
    if _tenant_bound(session):
        _withhold_counts(result)
    result["status"] = "ready"
    # A recheck may replace this schema in the background: the Workbench polls
    # while ``rechecking`` and swaps in the new one when ``schema_hash`` changes.
    result["rechecking"] = rechecking
    result["schema_hash"] = mapping_hash(bundle)
    log_endpoint_timing(
        "/schema/introspect",
        round((time.perf_counter() - t0) * 1000, 1),
        force=force,
        status="ready",
        rechecking=rechecking,
        entities=len(result.get("entities") or []),
        relationships=len(result.get("relationships") or []),
        warnings=len(result["warnings"]),
        source=(bundle.source.kind if bundle.source is not None else "unknown"),
    )
    return result


#: Largest ``sample`` ``GET /schema/properties`` accepts.
MAX_PROPERTY_SAMPLE = 1000


@app.get("/schema/properties", dependencies=[Depends(_check_compute_rate_limit)])
def schema_properties(
    collection: str,
    sample: int = Query(100, ge=1, le=MAX_PROPERTY_SAMPLE),
    session: _Session = Depends(_get_session),
):
    """Infer properties for a specific collection by sampling documents.

    The sample reads the collection directly, with no mapping that Layer 4 or
    Layer 5 could scope it by, so a tenant-bound session is refused with 403
    ``NO_MAPPING_FOR_VALIDATION``, as ``safe_execute_aql`` refuses an execute
    with no mapping (docs/multitenant_prd.md §9.3).
    """
    if not _COLLECTION_NAME_RE.fullmatch(collection):
        raise HTTPException(status_code=400, detail="Invalid collection name")
    if _tenant_bound(session):
        raise _tenant_session_refusal(
            "NO_MAPPING_FOR_VALIDATION",
            "Sampling a collection reads its documents without tenant "
            "scoping, so it is not available in a tenant-bound session.",
        )
    t0 = time.perf_counter()
    props = _sample_properties(session.db, collection, sample)
    log_endpoint_timing(
        "/schema/properties",
        round((time.perf_counter() - t0) * 1000, 1),
        collection=collection,
        sample_size=sample,
        properties=len(props),
    )
    return {"collection": collection, "sample_size": sample, "properties": props}


@app.get("/schema/summary")
def schema_summary(
    req: TranslateRequest,
    _: None = Depends(_check_compute_rate_limit),
):
    """Return a structured summary of the mapping for the visual graph editor."""
    t0 = time.perf_counter()
    mapping = _mapping_from_dict(req.mapping)
    if mapping is None:
        raise HTTPException(status_code=400, detail="mapping is required")
    resolver = MappingResolver(mapping)
    summary = resolver.schema_summary()
    log_endpoint_timing(
        "/schema/summary",
        round((time.perf_counter() - t0) * 1000, 1),
        entities=len(summary.get("entities") or []),
        relationships=len(summary.get("relationships") or []),
    )
    return summary


@app.get("/schema/statistics")
def schema_statistics(
    _: None = Depends(_check_compute_rate_limit),
    session: _Session = Depends(_get_session),
):
    """Compute and return cardinality statistics for the connected database.

    Returns collection counts, per-entity estimated counts, per-relationship
    fan-out/fan-in metrics, cardinality patterns, and selectivity ratios.

    The statistics count whole collections, every tenant's documents among
    them, so a tenant-bound session is refused with 403
    ``UNSCOPED_STATISTICS``.
    """
    if _tenant_bound(session):
        raise _tenant_session_refusal(
            "UNSCOPED_STATISTICS",
            "Schema statistics count every tenant's documents, so they are "
            "not available in a tenant-bound session.",
        )
    from ...schema_acquire import compute_statistics as _compute_stats
    from ...schema_acquire import read_cached_mapping as _read_cached

    t0 = time.perf_counter()
    graph_name = getattr(session, "graph_name", None)
    # Catalog model: read the analyzed mapping from the cache rather than build
    # it inline. A miss returns pending so this never blocks on the analyzer;
    # the sidecar (or "Refresh schema") populates the catalog.
    bundle = _read_cached(session.db, graph_name=graph_name)
    if bundle is None:
        # Mirror /schema/introspect: a catalog miss self-heals via a one-shot
        # background warm (deduped, so introspect + statistics firing together
        # share a single analysis pass) rather than staying pending forever.
        warming = _schedule_session_warm(session, graph_name)
        log_endpoint_timing(
            "/schema/statistics",
            round((time.perf_counter() - t0) * 1000, 1),
            status="pending",
            warming=warming,
        )
        return {
            "status": "pending",
            "warming": warming,
            "statistics": {},
            "elapsed_seconds": 0.0,
        }

    stats = _compute_stats(session.db, bundle)
    elapsed = round(time.perf_counter() - t0, 3)
    log_endpoint_timing(
        "/schema/statistics",
        round(elapsed * 1000, 1),
        status="ready",
        elapsed_seconds=elapsed,
    )
    return {"status": "ready", "statistics": stats, "elapsed_seconds": elapsed}


@app.get("/schema/status", dependencies=[Depends(_check_compute_rate_limit)])
def schema_status(
    cache_collection: str | None = None,
    cache_key: str | None = None,
    session: _Session = Depends(_get_session),
):
    """Report whether the schema has changed since the cached mapping was built.

    Cheap probe: runs ``db.collections()`` + per-collection ``count()`` +
    ``indexes()``. No document sampling, no AQL, no LLM call. Typical cost
    ~20 ms for a 50-collection schema.

    ``status`` values:

    * ``"unchanged"`` — the cached mapping is fully valid.
    * ``"stats_changed"`` — shape matches but counts differ; calling a
      mapping-consuming endpoint (e.g. ``/schema/introspect``) will refresh
      only the statistics block.
    * ``"shape_changed"`` — collection set, collection type, or an index
      set has changed; a mapping-consuming endpoint will re-introspect.
    * ``"no_cache"`` — no prior fingerprint recorded (e.g. first call
      after service start or after ``POST /schema/invalidate-cache``).

    Response also includes ``unchanged`` and ``needs_full_rebuild``
    convenience booleans and the four fingerprints (current + cached,
    shape + full) so callers can build their own diff UIs.

    Use this to skip expensive prompt rebuilds / view cache busts /
    downstream notifications when nothing has actually changed.
    """
    from ...schema_acquire import (
        DEFAULT_CACHE_COLLECTION,
        DEFAULT_CACHE_KEY,
    )
    from ...schema_acquire import (
        describe_schema_change as _describe,
    )

    t0 = time.perf_counter()
    report = _describe(
        session.db,
        cache_collection=cache_collection or DEFAULT_CACHE_COLLECTION,
        cache_key=cache_key or DEFAULT_CACHE_KEY,
    )
    log_endpoint_timing(
        "/schema/status",
        round((time.perf_counter() - t0) * 1000, 1),
        report_status=report.status,
        unchanged=bool(report.unchanged),
    )
    return {
        "status": report.status,
        "unchanged": report.unchanged,
        "needs_full_rebuild": report.needs_full_rebuild,
        "current_shape_fingerprint": report.current_shape_fingerprint,
        "current_full_fingerprint": report.current_full_fingerprint,
        "cached_shape_fingerprint": report.cached_shape_fingerprint,
        "cached_full_fingerprint": report.cached_full_fingerprint,
    }


@app.post("/schema/invalidate-cache", dependencies=[Depends(_check_compute_rate_limit)])
def schema_invalidate_cache(
    cache_collection: str | None = None,
    cache_key: str | None = None,
    persistent: bool = True,
    session: _Session = Depends(_get_session),
):
    """Drop the in-memory and (optionally) persistent mapping cache.

    The next call to ``/schema/introspect`` — or any other mapping-consuming
    endpoint — will re-introspect the schema unconditionally.

    Query parameters:

    * ``cache_collection`` — name of the persistent cache collection
      (default: ``arango_cypher_schema_cache``). Used only when
      ``persistent=true``.
    * ``cache_key`` — key inside the cache collection (default:
      ``mapping``). Used only when ``persistent=true``.
    * ``persistent`` — when ``true`` (default), both the in-memory and the
      persistent cache are dropped. When ``false``, only the in-memory
      (process-local) cache is dropped; the persistent cache survives
      and will be re-read on the next call from a cold process.

    Use ``persistent=false`` for targeted in-process invalidation (e.g.
    after an administrative action that you know only affects the current
    replica's view, not the shared database state).
    """
    from ...schema_acquire import (
        DEFAULT_CACHE_COLLECTION,
        DEFAULT_CACHE_KEY,
    )
    from ...schema_acquire import (
        invalidate_cache as _invalidate,
    )

    t0 = time.perf_counter()
    _invalidate(
        session.db,
        cache_collection=(cache_collection or DEFAULT_CACHE_COLLECTION) if persistent else None,
        cache_key=cache_key or DEFAULT_CACHE_KEY,
        graph_name=getattr(session, "graph_name", None),
    )
    log_endpoint_timing(
        "/schema/invalidate-cache",
        round((time.perf_counter() - t0) * 1000, 1),
        persistent=persistent,
    )
    return {"invalidated": True, "persistent": persistent}


@app.post("/schema/force-reacquire")
def schema_force_reacquire(
    _: None = Depends(_check_compute_rate_limit),
    session: _Session = Depends(_get_session),
):
    """Drop any cached mapping and rebuild from scratch via the analyzer.

    Operational tool for recovering from a poisoned cache: the previous
    ``get_mapping`` call fell back to the heuristic because the analyzer
    was not installed at that moment, the degraded bundle got persisted,
    and subsequent ``force=true`` introspects re-served the same cached
    bundle because the shape fingerprint did not change. This endpoint
    calls ``get_mapping(..., strategy="analyzer", force_refresh=True)`` —
    the hard form — which raises ``ImportError`` (surfaced as HTTP 503) if
    the analyzer is still unavailable instead of silently falling back.
    """
    from ...schema_acquire import get_mapping as _get_mapping

    t0 = time.perf_counter()
    try:
        bundle = _get_mapping(
            session.db,
            force_refresh=True,
            strategy="analyzer",
            graph_name=getattr(session, "graph_name", None),
        )
    except ImportError as exc:
        log_endpoint_timing(
            "/schema/force-reacquire",
            round((time.perf_counter() - t0) * 1000, 1),
            status="error",
            error_type="ImportError",
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "arangodb-schema-analyzer is not installed; cannot force a "
                "fresh analyzer mapping. Install it and retry, or call "
                "/schema/invalidate-cache to drop the cached entry and let "
                "the heuristic fallback run again. Underlying error: "
                f"{exc}"
            ),
        ) from exc

    source_kind = bundle.source.kind if bundle.source is not None else None
    source_notes = bundle.source.notes if bundle.source is not None else None
    warnings = _normalize_warnings((bundle.metadata or {}).get("warnings"))
    payload = {
        "source": {"kind": source_kind, "notes": source_notes},
        "warnings": warnings,
        "entity_count": len(bundle.conceptual_schema.get("entities") or []),
        "relationship_count": len(bundle.conceptual_schema.get("relationships") or []),
    }
    log_endpoint_timing(
        "/schema/force-reacquire",
        round((time.perf_counter() - t0) * 1000, 1),
        source=source_kind or "unknown",
        entities=payload["entity_count"],
        relationships=payload["relationship_count"],
        warnings=len(warnings),
    )
    return payload


@app.post("/schema/index/create", dependencies=[Depends(_check_compute_rate_limit)])
def create_index(
    req: CreateIndexRequest,
    session: _Session = Depends(_get_session),
):
    """WP-S3c: create an inverted index to accelerate fuzzy name matching.

    Consumes an ``IndexAdvisory`` (collection + field) surfaced by the NL
    entity resolver and creates an inverted index with a text analyzer on that
    field. The index spec is reconstructed here from the validated fields — the
    client never passes a free-form spec — so this endpoint can only create the
    one shape the advisory recommends.

    Idempotent: if an inverted index already covers the field it returns
    ``created=False`` instead of erroring, so the UI's one-click button is safe
    to press more than once (and safe after a background sidecar already added
    the index).
    """
    coll = req.collection
    field = req.field
    if not _COLLECTION_NAME_RE.fullmatch(coll):
        raise HTTPException(status_code=400, detail="Invalid collection name")
    if not field.strip():
        raise HTTPException(status_code=400, detail="Field name is required")
    t0 = time.perf_counter()
    db = session.db
    with _translate_errors("Index creation failed"):
        if not db.has_collection(coll):
            raise HTTPException(status_code=404, detail=f"Collection '{coll}' not found")
        collection = db.collection(coll)
        # Idempotency guard: don't add a second inverted index over the same
        # field. Mirrors the resolver's own index-coverage probe.
        for idx in sync(collection.indexes()):
            if str(idx.get("type", "")).lower() != "inverted":
                continue
            names = {(f.get("name") if isinstance(f, dict) else f) for f in (idx.get("fields") or [])}
            if field in names:
                log_endpoint_timing(
                    "/schema/index/create",
                    round((time.perf_counter() - t0) * 1000, 1),
                    collection=coll,
                    field=field,
                    created=False,
                )
                return {
                    "created": False,
                    "collection": coll,
                    "field": field,
                    "index": {"name": idx.get("name"), "id": idx.get("id")},
                    "message": "An inverted index already covers this field.",
                }
        spec = {
            "type": "inverted",
            "name": req.name or f"idx_fuzzy_{field}",
            "fields": [{"name": field, "analyzer": req.analyzer}],
        }
        created = collection.add_index(spec)
    log_endpoint_timing(
        "/schema/index/create",
        round((time.perf_counter() - t0) * 1000, 1),
        collection=coll,
        field=field,
        created=True,
    )
    return {"created": True, "collection": coll, "field": field, "index": created}


# ---------------------------------------------------------------------------
# Sample queries (query corpus files)
# ---------------------------------------------------------------------------
#
# The fixtures dir lives at <repo>/tests/fixtures, two levels up from
# this module after the audit-v2 #8 split (was one level under the
# pre-split flat-file layout).
_FIXTURES_DIR = Path(__file__).resolve().parent.parent.parent.parent / "tests" / "fixtures"


@app.get("/sample-queries")
def sample_queries(dataset: str | None = None):
    """Return sample Cypher queries from the query corpus files.

    Optionally filter by dataset name (e.g., 'movies', 'social').
    """
    import yaml

    t0 = time.perf_counter()
    corpora: list[dict[str, Any]] = []
    datasets_dir = _FIXTURES_DIR / "datasets"
    if not datasets_dir.is_dir():
        log_endpoint_timing(
            "/sample-queries",
            round((time.perf_counter() - t0) * 1000, 1),
            queries=0,
            datasets_dir_missing=True,
        )
        return {"queries": []}

    for corpus_file in sorted(datasets_dir.rglob("query-corpus.yml")):
        ds_name = corpus_file.parent.name
        if dataset and ds_name != dataset:
            continue
        try:
            entries = yaml.safe_load(corpus_file.read_text(encoding="utf-8")) or []
        except Exception:
            continue
        for entry in entries:
            if isinstance(entry, dict):
                entry["dataset"] = ds_name
                corpora.append(entry)

    log_endpoint_timing(
        "/sample-queries",
        round((time.perf_counter() - t0) * 1000, 1),
        queries=len(corpora),
        dataset_filter=dataset or "",
    )
    return {"queries": corpora}
