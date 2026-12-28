"""Security primitives for ``arango_cypher.service`` — sessions, rate
limit, SSRF guard, error redaction, and the Pydantic 422 handler.

Bundled per the audit-v2 #8 recommendation ("service/security.py
(session, SSRF, rate limit, CORS, error redaction)") rather than split
across one-purpose-each modules. CORS lives in :mod:`.app` because it
has to be installed at app-construction time; everything else is
collected here so a reviewer interested in the security surface can
read one ~330-LOC file instead of grepping across the package.

Re-exported through :mod:`arango_cypher.service` so the historical
``from arango_cypher.service import _Session, _TokenBucket, _check_compute_rate_limit, _sanitize_error, _check_connect_target, ...``
imports keep working across the split.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import socket
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlparse

from arango import ArangoClient
from arango.database import StandardDatabase
from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .app import _PUBLIC_MODE, _svc_logger, app
from .platform_auth import (
    PlatformTokenError,
    background_token,
    forwarded_token,
    open_minted_database,
    open_platform_database,
)

# ---------------------------------------------------------------------------
# Sessions (in-memory dict, TTL-based, LRU-evicted)
# ---------------------------------------------------------------------------

SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", "1800"))
MAX_SESSIONS = int(os.getenv("MAX_SESSIONS", "100"))


def _service_pkg_candidates() -> list[Any]:
    """All live objects representing the ``arango_cypher.service`` package.

    After a reload-and-restore dance (see
    :func:`tests.test_service_hardening.reload_service_clean` and
    :class:`tests.test_service_startup.TestImportTimeGuard`),
    ``sys.modules["arango_cypher.service"]`` can diverge from the
    ``arango_cypher.service`` attribute on the parent package — the
    fixture restores only the ``sys.modules`` slot while the parent
    attribute keeps pointing at the reloaded module. Tests then
    ``monkeypatch.setattr(svc, ...)`` against whichever object
    *their own* import path resolved to, and either object can be
    "the right one" depending on the test. Returning both lets the
    consumer scan for an explicit override regardless of which path
    the test patched.

    De-duplicates by identity to avoid double-counting when the two
    paths agree (the common case outside reload-heavy test files).
    """
    import sys

    seen: list[Any] = []
    pkg_via_sys = sys.modules.get("arango_cypher.service")
    if pkg_via_sys is not None:
        seen.append(pkg_via_sys)
    parent = sys.modules.get("arango_cypher")
    if parent is not None:
        pkg_via_attr = getattr(parent, "service", None)
        if pkg_via_attr is not None and not any(pkg_via_attr is p for p in seen):
            seen.append(pkg_via_attr)
    return seen


def _ttl_seconds() -> int:
    """Look up SESSION_TTL_SECONDS via the ``arango_cypher.service`` package
    rather than this submodule's local binding.

    Tests do ``monkeypatch.setattr(service, "SESSION_TTL_SECONDS", 1)`` to
    force expiry — that patches the package attribute (which is bound here
    via ``from .security import SESSION_TTL_SECONDS`` at the package level)
    but leaves ``arango_cypher.service.security.SESSION_TTL_SECONDS``
    untouched. We scan every live ``arango_cypher.service`` object (see
    :func:`_service_pkg_candidates`) and prefer the first explicit
    override — i.e. a value that differs from this submodule's local
    default — so the patch wins regardless of which package object the
    test happened to import. Falls back to the module-local binding when
    nothing has been overridden.
    """
    for pkg in _service_pkg_candidates():
        val = getattr(pkg, "SESSION_TTL_SECONDS", None)
        if val is not None and int(val) != SESSION_TTL_SECONDS:
            return int(val)
    return SESSION_TTL_SECONDS


def _max_sessions() -> int:
    """See :func:`_ttl_seconds` — same indirection for MAX_SESSIONS."""
    for pkg in _service_pkg_candidates():
        val = getattr(pkg, "MAX_SESSIONS", None)
        if val is not None and int(val) != MAX_SESSIONS:
            return int(val)
    return MAX_SESSIONS


class _Session:
    """Authenticated session carrying the connected DB and (optionally) a
    tenant binding.

    The ``tenant_id`` / ``tenant_key`` fields hold the per-session
    identifier the multi-tenant pipeline scopes every query against.
    They are set at ``/connect`` from the validated request and are
    never sourced from a request body thereafter (PRD
    ``docs/multitenant_prd.md`` §4). A ``None`` ``tenant_id`` means
    the session was opened in workbench / single-tenant mode; Layer 5
    refuses to validate any tenant-scoped access in that state (PRD §8).

    ``is_admin`` flags operator-style sessions that *may* opt into a
    documented cross-tenant bypass via a per-request flag (PRD §10).
    Admin sessions still go through Layer 5; only the explicit
    ``cross_tenant=True`` request flag relaxes the boundary, and that
    is Wave 9's concern.

    ``platform_token`` is set on sessions opened by ``/connect/platform``:
    the platform JWT the ``db`` handle currently authenticates with. Such a
    session follows the caller's forwarded JWT on every request (see
    :func:`_follow_platform_identity`) and holds no password.
    ``platform_user`` is that caller as the platform's integration sidecar
    names them, or ``None``; background work runs as this user (see
    :func:`background_database`).
    """

    __slots__ = (
        "token",
        "db",
        "client",
        "created_at",
        "last_used",
        "tenant_id",
        "tenant_key",
        "is_admin",
        "graph_name",
        "platform_token",
        "platform_user",
    )

    def __init__(
        self,
        token: str,
        db: StandardDatabase,
        client: ArangoClient,
        *,
        tenant_id: str | None = None,
        tenant_key: str | None = None,
        is_admin: bool = False,
        graph_name: str | None = None,
        platform_token: str | None = None,
        platform_user: str | None = None,
    ):
        self.token = token
        self.db = db
        self.client = client
        self.created_at = time.time()
        self.last_used = time.time()
        self.tenant_id = tenant_id
        self.tenant_key = tenant_key
        self.is_admin = is_admin
        # Optional named-graph scoping (PRD §7.4): when set, mapping-consuming
        # endpoints restrict introspection to this graph's collections.
        self.graph_name = graph_name
        self.platform_token = platform_token
        self.platform_user = platform_user

    def touch(self) -> None:
        self.last_used = time.time()

    @property
    def expired(self) -> bool:
        return (time.time() - self.last_used) > _ttl_seconds()


_sessions: dict[str, _Session] = {}


def _prune_expired() -> None:
    expired = [k for k, v in _sessions.items() if v.expired]
    for k in expired:
        s = _sessions.pop(k, None)
        if s:
            s.client.close()


def _evict_lru() -> None:
    """If session count exceeds MAX_SESSIONS, evict least-recently-used."""
    _prune_expired()
    while len(_sessions) >= _max_sessions():
        oldest_key = min(_sessions, key=lambda k: _sessions[k].last_used)
        s = _sessions.pop(oldest_key, None)
        if s:
            s.client.close()


#: Why a platform session's request was refused: it arrived without the
#: platform JWT the session authenticates with.
PLATFORM_TOKEN_MISSING = "This session uses your platform login, but the request did not carry it. Reload the page to sign in again."


def background_database(session: _Session) -> StandardDatabase:
    """The database handle for work that outlives this request.

    A platform session's forwarded JWT expires, and a background schema warm
    can run for minutes. When the integration sidecar knows the session's
    user, the work gets a token minted for that same user; otherwise, or off
    the platform, it keeps the session's own handle.
    """
    if session.platform_token is None:
        return session.db
    token = background_token(session.platform_user)
    if token is None:
        return session.db
    return open_minted_database(session.client, session.db.name, token)


def _follow_platform_identity(session: _Session, request: Request, *, via_session_header: bool) -> str | None:
    """Keep a platform session authenticated as the caller's current JWT.

    The platform rotates the JWT it forwards, so the one the session opened
    with expires long before the session does. Each request re-binds the
    ``db`` handle to the JWT that request carries. Returns why the request
    is refused, or ``None``: a platform session's request without a JWT is
    refused, never served on the stored token — that would let a request
    that bypassed the gateway act as the user who opened the session.

    When the session token itself arrived as ``Authorization: Bearer`` there
    is no header left for a JWT, so such a request is refused too.
    """
    if session.platform_token is None:
        return None
    token = forwarded_token(request) if via_session_header else None
    if token is None:
        return PLATFORM_TOKEN_MISSING
    if token != session.platform_token:
        try:
            session.db = open_platform_database(session.client, session.db.name, token)
        except PlatformTokenError as exc:
            return f"{exc}. Reload the page to sign in again."
        session.platform_token = token
    return None


def _get_session(request: Request) -> _Session:
    _prune_expired()
    # Prefer X-Arango-Session: the ArangoDB platform proxy replaces the standard
    # Authorization header with its own platform JWT before forwarding to the
    # BYOC container, making Bearer tokens unusable for app-level session auth.
    token = request.headers.get("X-Arango-Session", "")
    via_session_header = bool(token)
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if not token:
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    session = _sessions.get(token)
    if session is None or session.expired:
        if session and session.expired:
            _sessions.pop(token, None)
            session.client.close()
        raise HTTPException(status_code=401, detail="Session expired or invalid")
    refusal = _follow_platform_identity(session, request, via_session_header=via_session_header)
    if refusal is not None:
        raise HTTPException(status_code=401, detail=refusal)
    session.touch()
    return session


def _optional_session(request: Request) -> _Session | None:
    """Dependency: resolve the session from the request, or ``None``.

    Identical to :func:`_get_session` except it never raises — when no
    ``X-Arango-Session`` / ``Authorization: Bearer`` header is present,
    or the token is unknown / expired, the dependency returns ``None``
    instead of an HTTP 401. Use this on endpoints that *may* bind to a
    session (e.g. for tenant-bound NL translation) but must keep working
    when called anonymously (e.g. the pre-Wave-7 single-tenant
    workbench flow). Endpoints that require authentication should keep
    using :func:`_get_session`.
    """
    _prune_expired()
    token = request.headers.get("X-Arango-Session", "")
    via_session_header = bool(token)
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if not token:
        return None
    session = _sessions.get(token)
    if session is None or session.expired:
        if session and session.expired:
            _sessions.pop(token, None)
            session.client.close()
        return None
    if _follow_platform_identity(session, request, via_session_header=via_session_header) is not None:
        return None
    session.touch()
    return session


def _require_session_in_public_mode(request: Request) -> _Session | None:
    """Dependency: enforce session auth iff ``ARANGO_CYPHER_PUBLIC_MODE``.

    Used by endpoints that have a legitimate "no auth needed on a single-
    user dev box" mode (NL translation, correction CRUD, /connections)
    but must be locked down on a shared host. Returns the resolved
    session in public mode so callers that want to *use* the session
    (e.g. to bind the NL request to the authenticated DB) don't need a
    second dependency lookup; returns ``None`` in default mode so
    callers that don't need the session aren't forced to thread it.
    """
    if not _PUBLIC_MODE:
        return None
    return _get_session(request)


# ---------------------------------------------------------------------------
# Rate limiting (per-client token bucket; two pools — LLM-heavy vs CPU-heavy)
# ---------------------------------------------------------------------------

NL_RATE_LIMIT_PER_MINUTE = int(os.getenv("NL_RATE_LIMIT_PER_MINUTE", "10"))

# Second, cheaper bucket for the CPU-bound (non-LLM) endpoints — translate,
# validate, execute*, explain, aql-profile, schema/*, suggest-indexes,
# mapping/*-owl, tools/call. Defaults an order of magnitude higher than the
# LLM bucket per the audit-v2 finding #2 recommendation: high enough not to
# trip a normal interactive workflow, low enough to bound a runaway script.
# Override per-deployment via env. See docs/audits/2026-04-28-post-hardening-audit.md.
COMPUTE_RATE_LIMIT_PER_MINUTE = int(os.getenv("COMPUTE_RATE_LIMIT_PER_MINUTE", "100"))

# Third bucket, for ``POST /connect``: each attempt is a login against the
# target ArangoDB, so it is kept low and keyed by the client's address.
LOGIN_RATE_LIMIT_PER_MINUTE = int(os.getenv("LOGIN_RATE_LIMIT_PER_MINUTE", "20"))

#: Seconds in which an idle key refills to capacity (the buckets are per minute).
_BUCKET_WINDOW_S = 60.0


class _TokenBucket:
    """Per-key in-memory token bucket for rate limiting.

    Thread-safe (sync routes run in a thread pool). A key idle for a full
    window has refilled to capacity, so it is forgotten: that changes no
    answer, and keeps memory to the keys seen in the last minute however
    many distinct keys callers send.
    """

    __slots__ = ("_capacity", "_tokens", "_last_refill", "_lock")

    def __init__(self, capacity: int):
        self._capacity = capacity
        self._tokens: dict[str, float] = {}
        # Least recently used first, so idle keys are found at the front.
        self._last_refill: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            self._forget_idle(now)
            last = self._last_refill.get(key, now)
            elapsed = now - last
            current = self._tokens.get(key, float(self._capacity))
            current = min(self._capacity, current + elapsed * (self._capacity / _BUCKET_WINDOW_S))
            self._last_refill[key] = now
            self._last_refill.move_to_end(key)
            if current >= 1.0:
                self._tokens[key] = current - 1.0
                return True
            self._tokens[key] = current
            return False

    def _forget_idle(self, now: float) -> None:
        while self._last_refill:
            key, last = next(iter(self._last_refill.items()))
            if now - last < _BUCKET_WINDOW_S:
                return
            del self._last_refill[key]
            self._tokens.pop(key, None)


_nl_bucket = _TokenBucket(NL_RATE_LIMIT_PER_MINUTE)
_compute_bucket = _TokenBucket(COMPUTE_RATE_LIMIT_PER_MINUTE)
_login_bucket = _TokenBucket(LOGIN_RATE_LIMIT_PER_MINUTE)


def _address_key(request: Request) -> str:
    return "ip:" + (request.client.host if request.client else "anon")


def _client_key(request: Request) -> str:
    """Per-client rate-limit key: the session, else the client's address.

    A session token counts only when it names a live session
    (``X-Arango-Session``, or ``Authorization: Bearer``), and is stored
    hashed. Any other header value is ignored: a caller that sent a new
    made-up value on each request got a fresh bucket each time. Centralised
    so every rate-limit dependency keys identically.
    """
    token = request.headers.get("X-Arango-Session", "")
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if token and token in _sessions:
        return "session:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:32]
    return _address_key(request)


def _resolve_bucket(name: str) -> _TokenBucket:
    """Resolve a token bucket via the ``arango_cypher.service`` package.

    Same lazy-lookup rationale as :func:`_ttl_seconds`: tests do
    ``monkeypatch.setattr(svc, "_nl_bucket", new_bucket)`` to swap a
    capacity-1 bucket for the rate-limit suite. Scans every live
    package object (see :func:`_service_pkg_candidates`) and prefers
    the first override that's not this submodule's original instance,
    so the patch wins regardless of which package object the test
    imported. Falls back to the local binding otherwise.
    """
    local = globals()[name]
    for pkg in _service_pkg_candidates():
        bucket = getattr(pkg, name, None)
        if isinstance(bucket, _TokenBucket) and bucket is not local:
            return bucket
    return local


def _check_nl_rate_limit(request: Request) -> None:
    if not _resolve_bucket("_nl_bucket").allow(_client_key(request)):
        raise HTTPException(status_code=429, detail="Rate limit exceeded for NL endpoints")


def _check_login_rate_limit(request: Request, url: str, username: str) -> None:
    """Bucket for ``POST /connect`` (``LOGIN_RATE_LIMIT_PER_MINUTE``, 20/min).

    A login attempt has no session yet, so the key is the client's address
    plus the account it names (server URL and username): repeated password
    attempts against one account are bounded, while different users behind
    one proxy address do not share a bucket. The account part is hashed so
    no username is held in memory in clear.
    """
    account = hashlib.sha256(json.dumps([url, username]).encode("utf-8")).hexdigest()[:32]
    if not _resolve_bucket("_login_bucket").allow(f"login:{_address_key(request)}:{account}"):
        raise HTTPException(status_code=429, detail="Rate limit exceeded for connect attempts")


def _check_compute_rate_limit(request: Request) -> None:
    """Cheaper rate-limit bucket for the CPU-bound non-LLM endpoints.

    Applied to every route that reads or writes a database or the local
    stores: ``/translate``, ``/validate``, ``/execute*``, ``/explain``,
    ``/aql-profile``, ``/schema/*``, ``/suggest-indexes``,
    ``/mapping/*-owl``, ``/tools/call``, ``/graphs``,
    ``/session/*``, ``/connections``, ``/tenants*``, ``/examples`` and the
    corrections stores — see audit-v2 finding #2 for the cost-tier
    rationale. Default capacity is
    ``COMPUTE_RATE_LIMIT_PER_MINUTE`` (100/min), an order of magnitude
    above the LLM bucket so a normal interactive workflow never trips it.
    """
    if not _resolve_bucket("_compute_bucket").allow(_client_key(request)):
        raise HTTPException(status_code=429, detail="Rate limit exceeded for compute endpoints")


# ---------------------------------------------------------------------------
# Error / log redaction (URLs, IPs, credential-shaped tokens)
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s,;'\")\]}>]+", re.IGNORECASE)
_HOST_PORT_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
# Key-value credential forms (``password=hunter2``, ``api_key: sk-live-…``).
# ``\S+`` stops at whitespace so we don't eat the rest of the log line.
_CRED_RE = re.compile(
    r"(?:password|passwd|token|secret|api[_-]?key)\s*[:=]\s*\S+",
    re.IGNORECASE,
)
# ``Authorization: Bearer <token>`` (and ``Basic`` / ``Digest``) is handled
# separately because the value follows the *scheme* after a whitespace, and
# ``_CRED_RE`` would only consume "Bearer" and let the actual token leak.
_AUTH_HEADER_RE = re.compile(
    r"authorization\s*[:=]\s*(?:bearer|basic|digest|token)\s+\S+",
    re.IGNORECASE,
)

# ArangoDB collection name grammar: 1–256 chars, starts with a letter or
# underscore (system collections), rest may be letters / digits / underscore /
# hyphen. We validate any caller-supplied collection identifier against this
# before embedding it in an AQL f-string (e.g. `FOR t IN \`{name}\``), because
# backtick-interpolation is not a parameterisation boundary — a stray backtick
# or newline in the input would break out of the quote.
_COLLECTION_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,255}$")


def _sanitize_error(msg: str) -> str:
    """Strip URLs, IP addresses, and credential-like patterns from an error message."""
    msg = _URL_RE.sub("<redacted-url>", msg)
    msg = _HOST_PORT_RE.sub("<redacted-host>", msg)
    # ``_AUTH_HEADER_RE`` first so its multi-token match wins over
    # ``_CRED_RE``'s single-token "authorization: Bearer" prefix match.
    msg = _AUTH_HEADER_RE.sub("<redacted-credential>", msg)
    msg = _CRED_RE.sub("<redacted-credential>", msg)
    return msg


def _redact_value(val: Any) -> Any:
    """Recursive credential-pattern redaction on arbitrary JSON-shaped data."""
    if isinstance(val, str):
        return _sanitize_error(val)
    if isinstance(val, dict):
        return {k: _redact_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_value(v) for v in val]
    return val


def _sanitize_pydantic_errors(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip credential-shaped tokens from a Pydantic ``errors()`` list.

    Pydantic v2 echoes the offending ``input`` value back in every
    validation error, which is invaluable for client debugging *and*
    catastrophic for any payload that happened to embed a password
    (saved-correction notes, NL questions that quote a connection
    string, etc.). We can't drop ``input`` wholesale — the UI's
    "tell me what you sent that broke" affordance depends on it —
    so we walk the structure and run the same scalar-level
    :func:`_sanitize_error` redaction on every string value found,
    one nesting level deep (which is enough for every Pydantic input
    shape we currently emit).
    """
    cleaned: list[dict[str, Any]] = []
    for err in errors:
        new = dict(err)
        if "input" in new:
            new["input"] = _redact_value(new["input"])
        if "msg" in new and isinstance(new["msg"], str):
            new["msg"] = _sanitize_error(new["msg"])
        # Pydantic v2 attaches the raw ``Exception`` instance under
        # ``ctx['error']`` whenever a ``@field_validator`` raises (the
        # ``value_error`` family). The bare instance is not JSON-
        # serialisable — left in place it crashes the response encoder
        # before the 422 ever reaches the client. Stringify it (the
        # ``msg`` field already carries the human-readable form, so we
        # only need to keep ``ctx`` JSON-safe).
        if "ctx" in new and isinstance(new["ctx"], dict):
            new["ctx"] = {k: (str(v) if isinstance(v, BaseException) else v) for k, v in new["ctx"].items()}
        cleaned.append(new)
    return cleaned


@contextmanager
def _translate_errors(prefix: str, status_code: int = 500):
    """Convert any ``Exception`` raised inside the block into an ``HTTPException``.

    The detail is ``f"{prefix}: {_sanitize_error(str(exc))}"``. Existing
    ``HTTPException``\\ s are re-raised unchanged, so nested validators that
    already produced a richer status code (e.g. 400 / 422) are not masked
    to 500. Use this at every endpoint boundary that runs AQL or otherwise
    touches the DB, to keep the error-surface uniform and sanitised.
    """
    try:
        yield
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status_code,
            detail=f"{prefix}: {_sanitize_error(str(e))}",
        ) from e


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    # Body fragments help diagnose UI ↔ service contract drift but they
    # routinely contain credentials (saved-correction payloads echo
    # ``ARANGO_PASSWORD`` / ``ARANGO_PASS``, ``Authorization`` headers
    # leak via ``X-Arango-Session`` typos, etc.). Always run the same redaction
    # the error-translator uses, and skip body logging entirely in
    # public mode where the operator has signalled a hostile audience.
    safe_errors = _sanitize_pydantic_errors(list(exc.errors()))
    if _PUBLIC_MODE:
        _svc_logger.warning(
            "Pydantic 422 on %s %s: %s",
            request.method,
            request.url.path,
            safe_errors,
        )
    else:
        body = await request.body()
        body_preview = body[:200].decode("utf-8", errors="replace") if body else ""
        body_preview = _sanitize_error(body_preview) if body_preview else ""
        _svc_logger.warning(
            "Pydantic 422 on %s %s: %s | body[:200]=%s",
            request.method,
            request.url.path,
            safe_errors,
            body_preview,
        )
    return JSONResponse(status_code=422, content={"detail": safe_errors})


# ---------------------------------------------------------------------------
# /connect SSRF guard
# ---------------------------------------------------------------------------
#
# The /connect endpoint takes a caller-supplied URL and opens a TCP
# connection to it. That's intentional — the UI's connect dialog is the
# whole point of this product — but it also means an unauthenticated POST
# can probe arbitrary internal infrastructure from the service host (the
# class textbook SSRF). We can't fully block private targets without
# breaking the legitimate dev workflow ("connect to my localhost ArangoDB"),
# so the policy splits along trust:
#
#   * Always reject cloud-metadata literals (AWS / Azure / OpenStack /
#     GCP / Alibaba). There is no plausible reason to point this service
#     at 169.254.169.254, and the cost of a misclick is full IAM
#     credential exfiltration.
#   * In ``ARANGO_CYPHER_PUBLIC_MODE``, additionally reject any
#     literal-IP host inside RFC1918 / loopback / link-local / ULA so a
#     public deployment can't be coerced into reaching internal services.
#     Operators who deliberately allow private targets (e.g. a co-located
#     ArangoDB on the same VPC) opt in via
#     ``ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS``.
#
# We intentionally do *not* perform DNS resolution here. Resolving the
# host opens a second SSRF vector (DNS rebinding, slow targets used as a
# blocking-IO probe), and operators using DNS in front of private
# infra should pin via ``ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS`` anyway.

_PROXY_ENV_VARS = (
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "https_proxy",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
)

_BLOCK_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",  # AWS / Azure / OpenStack / DigitalOcean
        "100.100.100.200",  # Alibaba Cloud
        "metadata.google.internal",
        "metadata.goog",
        "metadata",  # GCP shorthand
    }
)
_BLOCK_METADATA_IPS = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("fd00:ec2::254"),  # AWS IPv6 metadata
    }
)
_PRIVATE_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _connect_allowed_hosts() -> frozenset[str]:
    """Operator-supplied allowlist of host strings that bypass the SSRF guard.

    Re-read on every call (not cached) so tests can monkeypatch the env
    var per case. The cost is one ``os.environ.get`` plus a string split
    per ``/connect`` request, which is negligible next to the TCP
    handshake the endpoint is about to perform.
    """
    raw = os.environ.get("ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS", "")
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def _admin_users() -> frozenset[str]:
    """ArangoDB usernames whose ``/connect`` may open an admin session.

    From ``ARANGO_CYPHER_ADMIN_USERS`` (comma-separated, case-sensitive like
    ArangoDB usernames); empty by default, so no session is an admin until an
    operator names users. Re-read on every call, as
    :func:`_connect_allowed_hosts` is, so tests can set it per case.
    """
    raw = os.environ.get("ARANGO_CYPHER_ADMIN_USERS", "")
    return frozenset(u.strip() for u in raw.split(",") if u.strip())


#: A host the OS may read as an IPv4 address: digits, hex digits, ``x`` and dots.
_NUMERIC_HOST_RE = re.compile(r"^[0-9a-fx.]+$")


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address *host* names without a DNS lookup, or ``None`` for a host name.

    ``ipaddress`` reads only the dotted form, but the resolver the connection
    goes through reads every form ``inet_aton`` does: decimal (``2852039166``),
    hex (``0xA9FEA9FE``), octal (``0251.0376.0251.0376``) and short
    (``169.254.43518``) all name 169.254.169.254, without DNS. Reading them the
    same way here keeps a respelling from getting past the guard. An
    IPv4-mapped IPv6 address (``::ffff:169.254.169.254``) reaches the IPv4
    host, so it is unwrapped.
    """
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not _NUMERIC_HOST_RE.match(host):
            return None
        try:
            # inet_aton parses; it never resolves a name.
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _check_connect_target(url: str) -> None:
    """Raise ``HTTPException(400)`` if ``url`` points at a forbidden target.

    See the module-level comment block above for the policy. The check
    is best-effort by design — a determined caller can wrap a forbidden
    address behind a public DNS name we can't see without resolving.
    The intent is to refuse the obvious foot-guns (literal cloud-metadata
    IPs, hard-coded RFC1918 hostnames in a public deployment) without
    pretending to provide complete network isolation; that's the job of
    the surrounding network/SG configuration.
    """
    try:
        parsed = urlparse(url if "://" in url else f"http://{url}")
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid connection URL") from exc
    host = (parsed.hostname or "").lower()
    if not host:
        raise HTTPException(status_code=400, detail="Connection URL is missing a host")

    allowlist = _connect_allowed_hosts()
    if host in allowlist:
        return

    # Strip IPv6 brackets that ``urlparse`` already removes from
    # ``hostname`` but a raw user-supplied IPv6 literal might still carry,
    # and a final dot: ``metadata.google.internal.`` is the same name.
    bare = host.strip("[]").rstrip(".")
    if not bare:
        raise HTTPException(status_code=400, detail="Connection URL is missing a host")

    if bare in _BLOCK_METADATA_HOSTS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Refusing to connect to cloud metadata service host. Set "
                "ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS if this is intentional."
            ),
        )

    ip = _literal_ip(bare)
    if ip is None:
        return

    if ip in _BLOCK_METADATA_IPS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Refusing to connect to cloud metadata IP. Set "
                "ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS if this is intentional."
            ),
        )

    if not _PUBLIC_MODE:
        return

    for net in _PRIVATE_NETWORKS:
        if ip in net:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Refusing to connect to private/loopback address {ip} in public mode. "
                    "Pin the literal via ARANGO_CYPHER_CONNECT_ALLOWED_HOSTS to override."
                ),
            )


def _walk_cause_chain(exc: BaseException) -> list[BaseException]:
    """Return the chain of exceptions from outer to root via __cause__/__context__."""
    seen: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in seen:
        seen.append(cur)
        cur = cur.__cause__ or cur.__context__
    return seen


def _describe_connect_error(exc: BaseException) -> str:
    """Build a diagnostic message for a /connect failure.

    The python-arango client wraps low-level transport failures (proxy
    rejections, DNS, TLS, credential rejection) in a generic
    ``ClientConnectionError`` ("Can't connect to host(s) within limit (N)"),
    which is not actionable. Walk the ``__cause__`` / ``__context__`` chain
    to surface the most specific root cause. When a proxy-tunnel failure
    is detected, also report which proxy env vars are set so the operator
    can correlate with a misconfigured sandbox / corporate proxy.
    """
    chain = _walk_cause_chain(exc)
    root_msg = str(chain[-1]) if chain else str(exc)
    top_msg = str(chain[0]) if chain else str(exc)

    parts: list[str] = [top_msg]
    if len(chain) > 1 and root_msg and root_msg != top_msg:
        parts.append(f"root cause: {root_msg}")

    joined = " | ".join(parts)
    lowered = joined.lower()

    if "tunnel connection failed" in lowered or "proxy" in lowered:
        proxies_set = [v for v in _PROXY_ENV_VARS if os.environ.get(v)]
        if proxies_set:
            parts.append(
                "hint: this process has proxy env vars set ("
                + ", ".join(proxies_set)
                + "). Unset them or add the ArangoDB host to NO_PROXY and restart."
            )
        else:
            parts.append(
                "hint: proxy tunnel rejected the connection but no proxy env vars "
                "are set in this process; check system / IDE sandbox proxy config."
            )

    return _sanitize_error(" | ".join(parts))
