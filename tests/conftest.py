from __future__ import annotations

import os
import sys
from pathlib import Path

# Before any test module imports arango_cypher.service: the service loads the
# repo .env at import, which names a real cluster, and its ARANGO_DB /
# ARANGO_URL then became the target of tests that read those variables.
# Tests get connection settings only from the environment they are run with.
# Live runs say so explicitly: `set -a; source .env; set +a; RUN_LIVE=1 ...`.
os.environ.setdefault("ARANGO_CYPHER_NO_DOTENV", "1")

import pytest

from tests.helpers.corpus import CorpusCase, load_all_cases


@pytest.fixture(autouse=True)
def _reset_rate_limit_buckets():
    """Give every test full service rate-limit buckets.

    The buckets (NL, compute, login) are process-global and keyed by client,
    and every ``TestClient`` shares the ``testclient`` address, so requests
    made by earlier tests would otherwise drain a bucket and turn a later
    test's request into a spurious 429.

    ``test_service_hardening`` reloads ``arango_cypher.service`` with
    ``importlib``, so several ``security`` module copies (each with its own
    bucket instances and its own ``_TokenBucket`` class) can be live at once.
    Every live ``arango_cypher.service*`` module is therefore scanned and each
    bucket-shaped attribute cleared, duck-typed rather than checked with
    ``isinstance`` against one copy of the class.
    """
    for name, mod in list(sys.modules.items()):
        if mod is None or not name.startswith("arango_cypher.service"):
            continue
        for attr in ("_nl_bucket", "_compute_bucket", "_login_bucket"):
            bucket = getattr(mod, attr, None)
            tokens = getattr(bucket, "_tokens", None)
            last_refill = getattr(bucket, "_last_refill", None)
            if isinstance(tokens, dict) and isinstance(last_refill, dict):
                tokens.clear()
                last_refill.clear()
    yield


@pytest.fixture(scope="session")
def corpus_cases() -> list[CorpusCase]:
    cases_dir = Path(__file__).parent / "fixtures" / "cases"
    return load_all_cases(cases_dir)


@pytest.fixture(autouse=True)
def _reset_tenant_plan_cache():
    """Isolate the module-global Layer-5 plan-shape cache (MT-6) per test.

    The certification LRU lives at module scope in
    ``arango_cypher.tenant_plan_validator``; without a reset a shape
    certified by one test could turn a later test's real-EXPLAIN into a
    silent cache hit (skipping the round-trip the later test may assert
    on). Clearing before each test keeps validator behaviour
    deterministic regardless of order.
    """
    from arango_cypher.tenant_plan_validator import reset_plan_cache

    reset_plan_cache()
    yield


@pytest.fixture
def without_constant_folding():
    """Translate without compile-time folding (``const_eval``).

    For tests that pin how a construct lowers to AQL using literal inputs:
    with folding on, ``any(x IN [1, 2] WHERE x > 1)`` is evaluated to
    ``true`` and the lowering a data-dependent list takes is never exercised.
    """
    from arango_cypher._translate_v0.const_eval import constant_folding
    from arango_cypher.api import clear_translate_cache

    # translate()'s cache keys on this switch too; clearing it as well keeps
    # each lowering test independent of what earlier tests translated.
    clear_translate_cache()
    with constant_folding(False):
        yield
    clear_translate_cache()
