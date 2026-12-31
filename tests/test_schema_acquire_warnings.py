"""Tests for analyzer-unavailable visibility plumbing (WP-28 / defect D2).

Covers the ``_attach_warning`` helper, the ``ImportError`` fallback branch
inside :func:`arango_cypher.schema_acquire._build_fresh_bundle`, the
``_bundle_needs_reacquire`` cache-bust predicate, and the
``get_mapping``-level retry that drops a cached ``ANALYZER_NOT_INSTALLED``
bundle once the analyzer becomes importable again.

All tests are offline — the analyzer is simulated by patching
``sys.modules["schema_analyzer"]`` rather than talking to a real DB.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from arango_query_core import MappingBundle, MappingSource

from arango_cypher import schema_acquire
from arango_cypher.schema_acquire import (
    _attach_warning,
    _build_fresh_bundle,
    _bundle_needs_reacquire,
    _cache_key,
    _mapping_cache,
    get_mapping,
)
from arango_cypher.schema_cache import bundle_from_doc, bundle_to_doc
from tests.helpers.db_identity import with_identity

# ---------------------------------------------------------------------------
# Mock db helper — small enough to duplicate rather than import from
# test_schema_acquire.py (keeps the warnings suite self-contained).
# ---------------------------------------------------------------------------


def _make_db(
    *,
    doc_collections: list[str] | None = None,
    edge_collections: list[str] | None = None,
    docs_by_collection: dict[str, list[dict[str, Any]]] | None = None,
) -> MagicMock:
    db = MagicMock()
    cols: list[dict[str, Any]] = []
    for name in doc_collections or []:
        cols.append({"name": name, "type": 2})
    for name in edge_collections or []:
        cols.append({"name": name, "type": 3})
    db.collections.return_value = cols
    docs_map = docs_by_collection or {}

    def _execute(query: str, bind_vars: dict[str, Any] | None = None, **kw: Any):
        bv = bind_vars or {}
        col_name = bv.get("@col")
        if col_name and col_name in docs_map:
            return iter(docs_map[col_name])
        return iter([])

    db.aql.execute = MagicMock(side_effect=_execute)
    db.name = "warnings_mock_db"

    col_mock = MagicMock()
    col_mock.count.return_value = 0
    col_mock.indexes.return_value = []
    db.collection.return_value = col_mock
    # Without a server and user the handle has no cache identity, and
    # get_mapping would never read the in-memory cache these tests seed.
    return with_identity(db)


def _mock_analyzer_modules(*, label: str = "User", collection: str = "users") -> dict[str, Any]:
    """Build a ``sys.modules`` patch dict that makes ``schema_analyzer`` importable."""
    mock_metadata = MagicMock()
    mock_metadata.model_dump.return_value = {
        "confidence": 0.95,
        "detectedPatterns": [],
        "warnings": [],
        "assumptions": [],
    }

    mock_result = MagicMock()
    mock_result.conceptual_schema = {
        "entities": [{"name": label, "labels": [label], "properties": []}],
        "relationships": [],
    }
    mock_result.physical_mapping = {
        "entities": {label: {"style": "COLLECTION", "collectionName": collection}},
        "relationships": {},
    }
    mock_result.metadata = mock_metadata

    mock_analyzer_cls = MagicMock()
    mock_analyzer_cls.return_value.analyze_physical_schema.return_value = mock_result

    def mock_export(analysis_dict: dict[str, Any], target: str = "cypher") -> dict[str, Any]:
        return {
            "conceptualSchema": analysis_dict["conceptualSchema"],
            "physicalMapping": analysis_dict["physicalMapping"],
            "metadata": analysis_dict["metadata"],
        }

    mock_module = MagicMock()
    mock_module.AgenticSchemaAnalyzer = mock_analyzer_cls
    mock_module.export_mapping = mock_export
    # Fingerprint helpers are called by _shape_fingerprint / _full_fingerprint
    # when schema_analyzer is importable. Return deterministic strings so
    # cache lookups are stable within a test.
    mock_module.fingerprint_physical_shape = MagicMock(return_value="mock-shape")
    mock_module.fingerprint_physical_counts = MagicMock(return_value="mock-full")

    # acquire_mapping_bundle imports this submodule too. Without it the import
    # succeeds only when an earlier test already loaded the real one.
    mock_owl = MagicMock()
    mock_owl.export_conceptual_model_as_owl_turtle = MagicMock(return_value=None)
    mock_module.owl_export = mock_owl

    return {"schema_analyzer": mock_module, "schema_analyzer.owl_export": mock_owl}


# ---------------------------------------------------------------------------
# _attach_warning
# ---------------------------------------------------------------------------


class TestAttachWarning:
    def test_attach_warning_roundtrip(self):
        """Warnings survive bundle -> dict -> bundle round-trips (cache path)."""
        bundle = MappingBundle(
            conceptual_schema={"entities": [], "relationships": []},
            physical_mapping={"entities": {}, "relationships": {}},
            metadata={"statistics": {}},
            source=MappingSource(kind="heuristic"),
        )
        augmented = _attach_warning(
            bundle,
            code="ANALYZER_NOT_INSTALLED",
            message="analyzer missing",
            install_hint="pip install arangodb-schema-analyzer",
        )

        assert bundle is not augmented
        assert bundle.metadata.get("warnings") is None
        warnings = augmented.metadata["warnings"]
        assert len(warnings) == 1
        assert warnings[0] == {
            "code": "ANALYZER_NOT_INSTALLED",
            "message": "analyzer missing",
            "severity": "warning",
            "install_hint": "pip install arangodb-schema-analyzer",
        }
        assert augmented.metadata.get("statistics") == {}

        rehydrated = bundle_from_doc(bundle_to_doc(augmented))
        assert rehydrated.metadata.get("warnings") == warnings

        twice = _attach_warning(augmented, code="OTHER", message="second warning")
        assert len(twice.metadata["warnings"]) == 2
        assert twice.metadata["warnings"][1] == {
            "code": "OTHER",
            "message": "second warning",
            "severity": "warning",
        }


# ---------------------------------------------------------------------------
# _build_fresh_bundle ImportError branch
# ---------------------------------------------------------------------------


class TestBuildFreshBundleImportErrorBranch:
    def test_importerror_branch_attaches_warning(self):
        db = _make_db(
            doc_collections=["customers"],
            docs_by_collection={"customers": [{"name": "Alice"}, {"name": "Bob"}]},
        )
        counter_before = schema_acquire._heuristic_fallback_counter

        with patch.dict(
            "sys.modules",
            {"schema_analyzer": None, "schema_analyzer.owl_export": None},
        ):
            bundle = _build_fresh_bundle(db, strategy="auto", include_owl=False)

        warnings = (bundle.metadata or {}).get("warnings") or []
        assert any(w.get("code") == "ANALYZER_NOT_INSTALLED" for w in warnings)
        only = next(w for w in warnings if w["code"] == "ANALYZER_NOT_INSTALLED")
        assert "schema-analyzer" in only["message"].lower() or "analyzer" in only["message"].lower()
        assert only["install_hint"].startswith("pip install")
        assert bundle.source is not None
        assert bundle.source.kind == "heuristic"
        assert schema_acquire._heuristic_fallback_counter == counter_before + 1


# ---------------------------------------------------------------------------
# _bundle_needs_reacquire
# ---------------------------------------------------------------------------


class TestBundleNeedsReacquire:
    def _heuristic_bundle_with_warning(self) -> MappingBundle:
        base = MappingBundle(
            conceptual_schema={"entities": [], "relationships": []},
            physical_mapping={"entities": {}, "relationships": {}},
            metadata={},
            source=MappingSource(kind="heuristic"),
        )
        return _attach_warning(
            base,
            code="ANALYZER_NOT_INSTALLED",
            message="analyzer missing",
            install_hint="pip install arangodb-schema-analyzer",
        )

    def test_bundle_needs_reacquire_when_analyzer_available(self):
        bundle = self._heuristic_bundle_with_warning()
        with patch.dict("sys.modules", _mock_analyzer_modules()):
            assert _bundle_needs_reacquire(bundle) is True

    def test_bundle_needs_reacquire_false_when_analyzer_missing(self):
        bundle = self._heuristic_bundle_with_warning()
        with patch.dict("sys.modules", {"schema_analyzer": None}):
            assert _bundle_needs_reacquire(bundle) is False

    def test_bundle_without_warning_never_reacquires(self):
        bundle = MappingBundle(
            conceptual_schema={"entities": [], "relationships": []},
            physical_mapping={"entities": {}, "relationships": {}},
            metadata={"statistics": {}},
            source=MappingSource(kind="heuristic"),
        )
        with patch.dict("sys.modules", _mock_analyzer_modules()):
            assert _bundle_needs_reacquire(bundle) is False


class TestAnalyzerVersionMismatch:
    """A mapping cached by another analyzer version is rebuilt, though the
    schema's fingerprints are unchanged: a new analyzer reads the same
    database differently."""

    @staticmethod
    def _analyzer_bundle(**metadata: Any) -> MappingBundle:
        return MappingBundle(
            conceptual_schema={"entities": [{"label": "User"}], "relationships": []},
            physical_mapping={
                "entities": {"User": {"style": "COLLECTION", "collectionName": "users"}},
                "relationships": {},
            },
            metadata=dict(metadata),
            source=MappingSource(kind="schema_analyzer_export"),
        )

    @staticmethod
    def _seed(db: Any, bundle: MappingBundle) -> None:
        """Cache *bundle* under the fingerprints get_mapping will compute, so
        only the analyzer version can make it rebuild."""
        import time as _time

        shape = schema_acquire._shape_fingerprint(db)
        full = schema_acquire._full_fingerprint(db)
        _mapping_cache[_cache_key(db)] = (bundle, _time.time(), shape, full)

    def test_the_same_version_is_kept(self, monkeypatch):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: "0.26.1")
        assert _bundle_needs_reacquire(self._analyzer_bundle(analyzerVersion="0.26.1")) is False

    def test_another_version_is_rebuilt(self, monkeypatch):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: "0.26.1")
        assert _bundle_needs_reacquire(self._analyzer_bundle(analyzerVersion="0.23.0")) is True

    def test_a_bundle_cached_before_versions_were_recorded_is_rebuilt(self, monkeypatch):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: "0.26.1")
        assert _bundle_needs_reacquire(self._analyzer_bundle()) is True

    def test_nothing_is_rebuilt_when_the_installed_version_is_unknown(self, monkeypatch):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: None)
        assert _bundle_needs_reacquire(self._analyzer_bundle(analyzerVersion="0.23.0")) is False

    @pytest.mark.parametrize("kind", ["explicit", "owl_turtle", "heuristic"])
    def test_a_mapping_the_analyzer_did_not_build_is_never_rebuilt_for_it(self, monkeypatch, kind):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: "0.26.1")
        bundle = MappingBundle(
            conceptual_schema={"entities": [], "relationships": []},
            physical_mapping={"entities": {}, "relationships": {}},
            metadata={},
            source=MappingSource(kind=kind),
        )
        assert _bundle_needs_reacquire(bundle) is False

    def test_an_analyzer_built_bundle_records_the_version(self, monkeypatch):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: "0.26.1")
        db = _make_db(doc_collections=["users"], docs_by_collection={"users": [{"name": "Alice"}]})
        with patch.dict("sys.modules", _mock_analyzer_modules()):
            bundle = schema_acquire.acquire_mapping_bundle(db)
        assert bundle.metadata["analyzerVersion"] == "0.26.1"

    def test_the_version_survives_the_persistent_cache(self):
        bundle = self._analyzer_bundle(analyzerVersion="0.26.1")
        assert bundle_from_doc(bundle_to_doc(bundle)).metadata["analyzerVersion"] == "0.26.1"

    def test_get_mapping_rebuilds_a_mapping_from_another_analyzer(self, monkeypatch):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: "0.26.1")
        _mapping_cache.clear()
        try:
            db = _make_db(doc_collections=["users"], docs_by_collection={"users": [{"name": "Alice"}]})
            stale = self._analyzer_bundle(analyzerVersion="0.23.0")
            with patch.dict("sys.modules", _mock_analyzer_modules()):
                self._seed(db, stale)
                fresh = get_mapping(db, strategy="auto", cache_collection=None, revalidate=True)
            assert fresh is not stale
            assert fresh.source is not None and fresh.source.kind == "schema_analyzer_export"
            assert fresh.metadata["analyzerVersion"] == "0.26.1"
        finally:
            _mapping_cache.clear()

    def test_get_mapping_keeps_a_mapping_from_the_installed_analyzer(self, monkeypatch):
        monkeypatch.setattr(schema_acquire, "installed_analyzer_version", lambda: "0.26.1")
        _mapping_cache.clear()
        try:
            db = _make_db(doc_collections=["users"], docs_by_collection={"users": [{"name": "Alice"}]})
            current = self._analyzer_bundle(analyzerVersion="0.26.1")
            with patch.dict("sys.modules", _mock_analyzer_modules()):
                self._seed(db, current)
                assert get_mapping(db, strategy="auto", cache_collection=None, revalidate=True) is current
        finally:
            _mapping_cache.clear()


# ---------------------------------------------------------------------------
# get_mapping cache-bust integration
# ---------------------------------------------------------------------------


class TestGetMappingReacquires:
    def setup_method(self) -> None:
        _mapping_cache.clear()

    def teardown_method(self) -> None:
        _mapping_cache.clear()

    def test_get_mapping_busts_cache_when_needs_reacquire(self):
        """A cached ANALYZER_NOT_INSTALLED bundle must be dropped once the
        analyzer is importable again, and the next call must return an
        analyzer-built bundle rather than the cached degraded one.
        """
        db = _make_db(
            doc_collections=["users"],
            docs_by_collection={"users": [{"name": "Alice"}]},
        )

        # Build a stub cached bundle carrying the warning. Use the same
        # fingerprint strings the mock module returns so `get_mapping`
        # treats the cache as shape-stable.
        cached = _attach_warning(
            MappingBundle(
                conceptual_schema={
                    "entities": [{"label": "User"}],
                    "relationships": [],
                },
                physical_mapping={
                    "entities": {
                        "User": {"style": "COLLECTION", "collectionName": "users"},
                    },
                    "relationships": {},
                },
                metadata={},
                source=MappingSource(kind="heuristic"),
            ),
            code="ANALYZER_NOT_INSTALLED",
            message="analyzer missing",
            install_hint="pip install arangodb-schema-analyzer",
        )

        # Pre-seed the in-memory cache with fingerprints that match the
        # mocked analyzer's fingerprint helpers — otherwise the shape
        # check will report "shape changed" and force a rebuild for the
        # wrong reason.
        key = _cache_key(db)
        import time as _time

        _mapping_cache[key] = (cached, _time.time(), "mock-shape", "mock-full")

        with patch.dict("sys.modules", _mock_analyzer_modules()):
            fresh = get_mapping(db, strategy="auto", cache_collection=None)

        # The analyzer fingerprint helpers returned deterministic strings,
        # so shape matches, `_bundle_needs_reacquire` fires, the cache is
        # dropped, and the resulting bundle comes from the mocked analyzer.
        assert fresh is not cached
        assert fresh.source is not None
        assert fresh.source.kind == "schema_analyzer_export"
        fresh_warnings = (fresh.metadata or {}).get("warnings") or []
        assert not any(w.get("code") == "ANALYZER_NOT_INSTALLED" for w in fresh_warnings)


class TestNormalizeWarnings:
    """The analyzer reports plain strings, _attach_warning dicts; responses get one shape."""

    def test_the_baseline_note_is_info_not_a_warning(self):
        from arango_cypher.schema_acquire import normalize_warnings

        assert normalize_warnings(
            ["LLM provider not configured; returning deterministic baseline inference"]
        ) == [
            {
                "code": "ANALYZER_BASELINE_NO_LLM",
                "message": "LLM provider not configured; returning deterministic baseline inference",
                "severity": "info",
            }
        ]

    def test_unknown_strings_are_warnings_and_blanks_are_dropped(self):
        from arango_cypher.schema_acquire import normalize_warnings

        [w] = normalize_warnings(["  something odd  ", "", "   "])
        assert w["message"] == "something odd" and w["severity"] == "warning"
        assert re.fullmatch(r"ANALYZER_NOTE:[0-9a-f]{8}", w["code"])

    def test_each_analyzer_note_gets_its_own_code(self):
        """Clients key dismissals on the code: a shared code let one dismissal
        hide every other analyzer note, including later ones."""
        from arango_cypher.schema_acquire import normalize_warnings

        a, b = normalize_warnings(
            ["edge collection x has no endpoints", "edge collection y has no endpoints"]
        )
        assert a["code"] != b["code"]
        assert normalize_warnings(["edge collection x has no endpoints"])[0]["code"] == a["code"]

    def test_a_leading_category_is_kept_in_the_code(self):
        from arango_cypher.schema_acquire import normalize_warnings

        [w] = normalize_warnings(["ORPHAN_AUTOGRAPH_KG: graph g has no corpus"])
        assert w["code"].startswith("ORPHAN_AUTOGRAPH_KG:")

    def test_a_bare_string_is_one_warning_and_other_shapes_none(self):
        from arango_cypher.schema_acquire import normalize_warnings

        assert [w["message"] for w in normalize_warnings("oops")] == ["oops"]
        assert normalize_warnings({"code": "X", "message": "m"}) == []
        assert normalize_warnings(42) == []

    def test_dicts_are_sanitized(self):
        from arango_cypher.schema_acquire import normalize_warnings

        raw = [
            {"code": "X", "message": "  m  ", "severity": "error", "install_hint": "pip install y"},
            {"code": 42, "message": "n", "severity": "loud", "install_hint": {"bad": True}},
            {"code": "Z"},
            {"code": "W", "message": "   "},
            7,
            None,
        ]
        out = normalize_warnings(raw)
        assert out[0] == {"code": "X", "message": "m", "severity": "error", "install_hint": "pip install y"}
        assert len(out) == 2 and out[1]["message"] == "n" and out[1]["severity"] == "warning"
        assert out[1]["code"].startswith("ANALYZER_NOTE:") and "install_hint" not in out[1]

    def test_none_is_empty(self):
        from arango_cypher.schema_acquire import normalize_warnings

        assert normalize_warnings(None) == []
