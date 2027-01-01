"""``CALL arango.search_text`` (``arango_cypher/extensions/search_procedures.py``).

What a search finds is checked on ArangoDB with the field service questions
T1-T6 (``tests/integration/test_field_service_live.py``).
"""

from __future__ import annotations

from typing import Any

import pytest
from arango_query_core import CoreError, ExtensionPolicy, ExtensionRegistry, MappingBundle

from arango_cypher import register_all_extensions, translate
from arango_cypher._translate_v0.semantic_errors import CypherSemanticError
from tests.helpers.mapping_fixtures import mapping_bundle_for

MAPPING = mapping_bundle_for("text_search")


def _translate(query: str, *, mapping: MappingBundle = MAPPING, policy: Any = None, **kw: Any) -> Any:
    registry = ExtensionRegistry(policy=policy or ExtensionPolicy(enabled=True))
    register_all_extensions(registry)
    return translate(query, mapping=mapping, registry=registry, **kw)


def _refused(query: str, **kw: Any) -> CoreError:
    with pytest.raises(CoreError) as info:
        _translate(query, **kw)
    return info.value


@pytest.mark.parametrize("case_id", ["C1429", "C1430", "C1431", "C1432"])
def test_goldens(corpus_cases: Any, case_id: str) -> None:
    case = next(c for c in corpus_cases if c.id == case_id)
    out = _translate(case.cypher, mapping=mapping_bundle_for(case.mapping_fixture))
    assert out.aql.strip() == case.expected_aql.strip()
    assert out.bind_vars == case.expected_bind_vars


def test_the_limit_counts_matches_of_the_label_only() -> None:
    aql = _translate("CALL arango.search_text('Note', 'body', 'late', 3) YIELD node").aql
    label, sort = aql.index("FILTER _search_node[@searchTypeField]"), aql.index("SORT _search_score DESC")
    assert label < sort < aql.index("LIMIT @searchLimit")


def test_two_searches_keep_their_own_bind_variables() -> None:
    out = _translate(
        "CALL arango.search_text('Ticket', 'summary', 'late', 1) YIELD node AS t "
        "CALL arango.search_text('Note', 'body', 'early', 2) YIELD node AS n RETURN t, n"
    )
    assert {"late", "early", 1, 2, "tickets", "documents"} <= {
        v for v in out.bind_vars.values() if not isinstance(v, list)
    }


def test_the_text_and_limit_can_be_parameters() -> None:
    out = _translate(
        "CALL arango.search_text('Note', 'body', $q, $k) YIELD node", params={"q": "late", "k": 2}
    )
    assert "TOKENS(@q, @searchAnalyzer)" in out.aql and "LIMIT @k" in out.aql
    assert {"q", "k"} <= out.bind_vars.keys() and not {"searchText", "searchLimit"} & out.bind_vars.keys()


def test_the_with_header_lists_collections_and_not_the_view() -> None:
    out = _translate(
        "CALL arango.search_text('Ticket', 'summary', 'x') YIELD node MATCH (node)-->(s) RETURN s"
    )
    header = out.aql.splitlines()[0]
    assert header.startswith("WITH ") and "searchView" not in header
    assert "tickets" in [v for k, v in out.bind_vars.items() if k.startswith("@withCollection")]


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ("'Note', 'body'", "InvalidNumberOfArguments"),
        ("'Note', 'body', 'late', 3, 4", "InvalidNumberOfArguments"),
        ("$label, 'body', 'late'", "InvalidArgumentType"),
        ("'Note', 'bo' + 'dy', 'late'", "InvalidArgumentType"),
        ("'', 'body', 'late'", "InvalidArgumentType"),
        ("'Note', 'body', 3", "InvalidArgumentType"),
        ("'Note', 'body', ['late']", "InvalidArgumentType"),
        ("'Note', 'body', $words", "InvalidArgumentType"),
        ("'Note', 'body', 'late', 0", "InvalidArgumentType"),
        ("'Note', 'body', 'late', -1", "InvalidArgumentType"),
        ("'Note', 'body', 'late', 1.5", "InvalidArgumentType"),
        ("'Note', 'body', 'late', true", "InvalidArgumentType"),
        ("'Note', 'body', 'late', null", "InvalidArgumentType"),
        ("'Note', 'body', 'late', $flag", "InvalidArgumentType"),
        ("'Note', 'body', 'late', $none", "InvalidArgumentType"),
    ],
)
def test_wrong_arguments_are_refused(arguments: str, error: str) -> None:
    params = {"label": "Note", "words": ["late"], "flag": True, "none": None}
    refusal = _refused(f"CALL arango.search_text({arguments}) YIELD node", params=params)
    assert isinstance(refusal, CypherSemanticError) and refusal.neo4j_error == error
    assert "arango.search_text" in str(refusal)


def test_a_property_without_a_text_index_is_refused_with_what_can_be_searched() -> None:
    refusal = _refused("CALL arango.search_text('Ticket', 'status', 'open') YIELD node")
    assert refusal.code == "SEARCH_INDEX_MISSING" and "it can search Ticket.summary" in str(refusal)
    refusal = _refused("CALL arango.search_text('Site', 'name', 'x') YIELD node")
    assert refusal.code == "SEARCH_INDEX_MISSING" and "no property of Site" in str(refusal)


def test_an_unknown_label_or_output_is_refused() -> None:
    assert _refused("CALL arango.search_text('Nope', 'body', 'x') YIELD node").code == "MAPPING_NOT_FOUND"
    refusal = _refused("CALL arango.search_text('Note', 'body', 'x') YIELD doc RETURN doc")
    assert "outputs: node, score" in str(refusal)


def test_a_label_stored_in_several_collections_is_refused() -> None:
    physical = {**MAPPING.physical_mapping}
    physical["entities"] = {
        **physical["entities"],
        "Any": {"style": "UNION", "collectionNames": ["tickets", "documents"]},
    }
    union = MappingBundle(
        conceptual_schema=MAPPING.conceptual_schema, physical_mapping=physical, metadata=MAPPING.metadata
    )
    refusal = _refused("CALL arango.search_text('Any', 'body', 'x') YIELD node", mapping=union)
    assert refusal.code == "UNSUPPORTED" and "each of its labels" in str(refusal)


def test_the_extension_policy_applies() -> None:
    query = "CALL arango.search_text('Note', 'body', 'x') YIELD node"
    assert _refused(query, policy=ExtensionPolicy(enabled=False)).code
    denied = ExtensionPolicy(enabled=True, denylist={"arango.search_text"})
    assert _refused(query, policy=denied).code
