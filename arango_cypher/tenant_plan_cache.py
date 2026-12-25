"""MT-6 — the plan-shape certification cache of Layer 5.

Moved out of :mod:`arango_cypher.tenant_plan_validator`, which consults it
in :func:`~arango_cypher.tenant_plan_validator.validate_plan`.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import Any

from .nl2cypher.tenant_scope import EntityTenantRole, TenantScopeManifest

# The EXPLAIN round-trip + plan walk is the dominant cost of Layer 5
# (PRD §9: "One EXPLAIN round-trip per execute. Typical: 5–20 ms.").
# The structural pass/fail decision depends on the query text, the
# schema and the bind values, except the ``@tenantId`` value:
# :func:`validate_plan` EXPLAINs with a random per-call sentinel
# substituted for ``@tenantId``, so the plan (and whether the walk
# accepts it) is the same for every session tenant. Every other bind
# value can change the plan: ``@@c`` names the collection scanned,
# ``d.@f`` the attribute a FILTER tests. We therefore cache "this (aql,
# binds, schema) shape is structurally safe" and reuse it across
# sessions and tenants, never across other bind values.
#
# Safety invariants (why this cannot leak):
#   * The cache key fingerprints the AQL text, every bind value except
#     ``@tenantId``'s, **and** the full schema
#     inputs the walker reads (manifest roles / denorm fields /
#     tenant_entity, sharding profile, collection→entity map). Any
#     schema change yields a different key — a stale certification is
#     never consulted (PRD §9: "TTL bounded by mapping fingerprint so a
#     schema change invalidates certifications").
#   * Only structural PASSes are cached. Violations and transient
#     EXPLAIN failures are never cached (a transient DB error must not
#     poison the shape; a real violation is cheap to re-derive).
#   * The per-call bind-var checks (session has a tenant; a present
#     ``@tenantId`` bind equals the session tenant) ALWAYS run, even on
#     a cache hit — the cache only skips the EXPLAIN + structural walk,
#     never the session-identity gate.
#   * Every pass is still logged (with the certified plan digest and a
#     ``cache=hit`` marker) so the audit trail from PRD §9 is intact.
#
# The cache is thread-safe (FastAPI runs sync routes on a threadpool)
# and bounded (LRU eviction). ``TENANT_PLAN_CACHE_SIZE=0`` disables it.


@dataclass(frozen=True)
class CachedCertification:
    """A cached Layer-5 structural PASS for one (aql, binds, schema) shape.

    ``touches_tenant_data`` is memoised so the per-call bind-var gate
    can run on a cache hit without re-walking the plan. ``plan_digest``
    is the digest of the plan that was certified, echoed into the
    ``TENANT_SCOPE_OK`` audit line on subsequent hits.
    """

    touches_tenant_data: bool
    plan_digest: str


class PlanCertificationCache:
    """Bounded, thread-safe LRU of structural Layer-5 certifications.

    Keyed by an ``(aql, binds, schema)`` digest (see
    :func:`plan_cache_key`). ``maxsize <= 0`` disables caching
    entirely (env kill-switch). ``ttl_seconds > 0`` adds a wall-clock
    freshness bound on top of the fingerprint-based invalidation
    (defence in depth against optimiser plan drift on an unchanged
    schema); ``0`` relies solely on the schema fingerprint in the key.
    """

    def __init__(self, *, maxsize: int, ttl_seconds: float) -> None:
        self._maxsize = maxsize
        self._ttl = ttl_seconds
        self._data: OrderedDict[str, tuple[float, CachedCertification]] = OrderedDict()
        self._lock = Lock()
        self._hits = 0
        self._misses = 0

    @property
    def enabled(self) -> bool:
        return self._maxsize > 0

    def get(self, key: str) -> CachedCertification | None:
        if not self.enabled:
            return None
        with self._lock:
            item = self._data.get(key)
            if item is None:
                self._misses += 1
                return None
            ts, cert = item
            if self._ttl > 0 and (time.monotonic() - ts) > self._ttl:
                # Expired — treat as a miss and drop the stale entry.
                del self._data[key]
                self._misses += 1
                return None
            self._data.move_to_end(key)
            self._hits += 1
            return cert

    def put(self, key: str, cert: CachedCertification) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._data[key] = (time.monotonic(), cert)
            self._data.move_to_end(key)
            while len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total = self._hits + self._misses
            return {
                "enabled": self.enabled,
                "size": len(self._data),
                "maxsize": self._maxsize,
                "ttl_seconds": self._ttl,
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": (self._hits / total) if total else 0.0,
            }


def _cache_maxsize_from_env() -> int:
    try:
        return int(os.getenv("TENANT_PLAN_CACHE_SIZE", "512"))
    except ValueError:
        return 512


def _cache_ttl_from_env() -> float:
    try:
        return max(0.0, float(os.getenv("TENANT_PLAN_CACHE_TTL_SECONDS", "0")))
    except ValueError:
        return 0.0


PLAN_CACHE = PlanCertificationCache(
    maxsize=_cache_maxsize_from_env(),
    ttl_seconds=_cache_ttl_from_env(),
)


def plan_cache_stats() -> dict[str, Any]:
    """Return Layer-5 plan-cache counters (PRD §9 hit-rate reporting)."""
    return PLAN_CACHE.stats()


def reset_plan_cache() -> None:
    """Clear the plan-cache and its counters.

    Intended for tests and for an operator-triggered schema-refresh
    hook; production correctness never depends on it because the schema
    fingerprint is part of the cache key.
    """
    PLAN_CACHE.clear()


def schema_fingerprint(
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str] | None,
) -> str:
    """Canonical digest of every schema input the plan walker reads.

    Captures the manifest fields that drive per-collection role /
    tenant-field decisions (``tenant_entity`` and each entity's role,
    denorm field, reachability and scoping path), the sharding profile
    (layout kinds + smartgraph attributes), and the collection→entity
    map. Anything that could change a structural pass/fail decision is
    in here, so a differing schema always yields a differing key.
    """
    entities = {}
    for name, scope in manifest.entities.items():
        role = getattr(scope, "role", None)
        entities[name] = {
            "role": role.value if isinstance(role, EntityTenantRole) else str(role),
            "denorm_field": getattr(scope, "denorm_field", None),
            "reachable_from_tenant": getattr(scope, "reachable_from_tenant", None),
            "scoping_path": list(getattr(scope, "scoping_path", ()) or ()),
        }
    canonical = json.dumps(
        {
            "tenant_entity": manifest.tenant_entity,
            "entities": entities,
            "sharding_profile": sharding_profile or {},
            "collection_to_entity": collection_to_entity or {},
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def plan_cache_key(
    aql: str,
    bind_vars: dict[str, Any] | None,
    manifest: TenantScopeManifest,
    sharding_profile: dict[str, Any] | None,
    collection_to_entity: dict[str, str] | None,
) -> str | None:
    """The cache key of one validation: the AQL text, every bind value
    but ``tenantId``'s, and :func:`schema_fingerprint`.

    ``None`` (do not cache) when a bind value does not serialise to JSON:
    such a call is validated in full rather than keyed on a lossy form
    of its binds.
    """
    binds = {k: v for k, v in (bind_vars or {}).items() if k != "tenantId"}
    try:
        canonical_binds = json.dumps(binds, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return None
    payload = "\0".join(
        (aql, canonical_binds, schema_fingerprint(manifest, sharding_profile, collection_to_entity))
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
