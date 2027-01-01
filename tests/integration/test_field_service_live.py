"""Text, geospatial and vector search in Cypher, asked of a real ArangoDB.

Every question of the field service data runs in both layouts. One that the
translator cannot answer yet is a strict expected failure that names the work
package it waits for (``tests/fixtures/field_service/README.md``).

The AQL written by hand at the end proves that the data and indexes are right,
so that an expected failure is the translator's, and shows the query shape each
work package has to reach.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient
from arango_query_core import CoreError, ExtensionPolicy, ExtensionRegistry

from arango_cypher import translate
from arango_cypher.extensions import register_all_extensions
from arango_cypher.schema_acquire import describe_schema_change, get_mapping
from tests.helpers import field_service as fs

pytestmark = pytest.mark.integration

DATA = fs.field_service()
QUESTIONS = fs.questions()
BY_ID = {q.id: q for q in QUESTIONS}
_DB = "arango_cypher_field_service_it"


def _databases(client: Any, user: str, password: str, prefix: str, **load: Any) -> Iterator[dict[str, Any]]:
    """A new database per layout, dropped afterwards."""
    system = client.db("_system", username=user, password=password)
    names = {layout.name: f"{prefix}_{layout.name}" for layout in fs.LAYOUTS}
    try:
        handles = {}
        for layout in fs.LAYOUTS:
            system.delete_database(names[layout.name], ignore_missing=True)
            system.create_database(names[layout.name])
            handles[layout.name] = client.db(names[layout.name], username=user, password=password)
            fs.load(handles[layout.name], DATA, layout, **load)
        yield handles
    finally:
        for name in names.values():
            system.delete_database(name, ignore_missing=True)


@pytest.fixture(scope="module")
def databases() -> Iterator[dict[str, Any]]:
    client = ArangoClient(hosts=os.environ.get("ARANGO_URL", "http://localhost:28529"))
    user, password = os.environ.get("ARANGO_USER", "root"), os.environ.get("ARANGO_PASS", "openSesame")
    yield from _databases(client, user, password, _DB)


@pytest.fixture(scope="module")
def vector_databases(arango_vector_server: tuple[Any, str, str]) -> Iterator[dict[str, Any]]:
    yield from _databases(*arango_vector_server, f"{_DB}_vector", vector_lists=1)


def _ask(db: Any, layout: fs.Layout, question: fs.Question) -> list[dict[str, Any]]:
    registry = ExtensionRegistry(policy=ExtensionPolicy(enabled=True))
    register_all_extensions(registry)
    result = translate(
        question.cypher, mapping=fs.mapping(layout), registry=registry, params=dict(question.params)
    )
    rows = db.aql.execute(result.aql, bind_vars=result.bind_vars)
    # A single returned column comes back as its bare value.
    return [row if isinstance(row, dict) else {"x": row} for row in rows]


def _check(db: Any, layout: fs.Layout, question: fs.Question) -> None:
    if question.refused:
        with pytest.raises(CoreError) as refusal:
            _ask(db, layout, question)
        assert refusal.value.code == question.refused
        return
    rows = _ask(db, layout, question)
    if question.counts is not None:
        assert {row["x"]: row["n"] for row in rows} == question.counts
        return
    found = [row["x"] for row in rows if row["x"] not in question.undecided]
    expected = list(question.answer or ())
    if not question.ordered:
        found, expected = sorted(found), sorted(expected)
    assert found == expected


def _cases(*, vector: bool) -> list[Any]:
    # Only these ways of failing are expected: a wrong answer, or a refusal. A
    # query that ArangoDB rejects is a bug of its own, so it is not excused.
    return [
        pytest.param(
            q,
            id=q.id,
            marks=[
                pytest.mark.xfail(
                    reason=f"waits for {q.waits_for}", strict=True, raises=(AssertionError, CoreError)
                )
            ]
            if q.waits_for
            else [],
        )
        for q in QUESTIONS
        if ("vector" in q.needs) is vector
    ]


@pytest.mark.parametrize("question", _cases(vector=False))
@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_a_question_has_its_answer(
    databases: dict[str, Any], layout: fs.Layout, question: fs.Question
) -> None:
    _check(databases[layout.name], layout, question)


@pytest.mark.parametrize("question", _cases(vector=True))
@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_a_vector_question_has_its_answer(
    vector_databases: dict[str, Any], layout: fs.Layout, question: fs.Question
) -> None:
    _check(vector_databases[layout.name], layout, question)


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_an_acquired_mapping_can_be_searched(databases: dict[str, Any], layout: fs.Layout) -> None:
    """The view is read from the database, and a change to it is noticed."""
    db = databases[layout.name]
    mapping = get_mapping(db, force_refresh=True)
    entities = mapping.physical_mapping["entities"]
    [label] = [name for name in entities if name.lower() in ("ticket", "tickets")]
    assert entities[label]["textIndexes"] == [
        {"view": layout.view, "analyzer": fs.ANALYZER, "fields": ["body"]}
    ]

    registry = ExtensionRegistry(policy=ExtensionPolicy(enabled=True))
    register_all_extensions(registry)
    query = f"CALL arango.search_text('{label}', 'body', 'late delivery') YIELD node RETURN node._key AS x"
    out = translate(query, mapping=mapping, registry=registry)
    found = [row["x"] for row in db.aql.execute(out.aql, bind_vars=out.bind_vars)]
    assert sorted(found) == sorted(BY_ID["T1"].answer or ())

    assert describe_schema_change(db).status == "unchanged"
    db.create_arangosearch_view("one_more", {"links": {layout.labels["Note"]: {"includeAllFields": True}}})
    try:
        assert describe_schema_change(db).status == "shape_changed"
    finally:
        db.delete_view("one_more")


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_a_text_may_come_from_each_row(databases: dict[str, Any], layout: fs.Layout) -> None:
    """Null and a text with no words find nothing, and the limit is per search."""
    registry = ExtensionRegistry(policy=ExtensionPolicy(enabled=True))
    register_all_extensions(registry)
    query = (
        "UNWIND ['late delivery', '?', '', null, 'delivery'] AS words "
        "CALL arango.search_text('Ticket', 'body', words, 1) YIELD node, score "
        "RETURN words AS x, count(node) AS n"
    )
    out = translate(query, mapping=fs.mapping(layout), registry=registry)
    rows = databases[layout.name].aql.execute(out.aql, bind_vars=out.bind_vars)
    assert {row["x"]: row["n"] for row in rows} == {"late delivery": 1, "delivery": 1}


# -- by hand -------------------------------------------------------------------


def _plan(db: Any, query: str, bind_vars: dict[str, Any]) -> set[str]:
    return {node["type"] for node in db.aql.explain(query, bind_vars=bind_vars)["nodes"]}


def _only(layout: fs.Layout, label: str) -> str:
    return f"AND d.kind == '{label}'" if layout.labelled else ""


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_the_text_view_finds_the_tickets(databases: dict[str, Any], layout: fs.Layout) -> None:
    db = databases[layout.name]
    query = (
        "FOR d IN @@view SEARCH ANALYZER(TOKENS(@words, @analyzer) ALL IN d.body, @analyzer) "
        f"OPTIONS {{ collections: [@tickets] }} FILTER true {_only(layout, 'Ticket')} "
        "LET s = BM25(d) SORT s DESC LIMIT @k RETURN d._key"
    )
    for question, words, k in (("T1", "late delivery", 100), ("T2", "renewal price", 2)):
        bind_vars = {
            "@view": layout.view,
            "tickets": layout.labels["Ticket"],
            "analyzer": fs.ANALYZER,
            "words": words,
            "k": k,
        }
        found, stated = list(db.aql.execute(query, bind_vars=bind_vars)), list(BY_ID[question].answer or ())
        assert (found == stated) if BY_ID[question].ordered else (sorted(found) == stated)
        assert "EnumerateViewNode" in _plan(db, query, bind_vars)


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_the_geo_index_finds_the_sites_near_the_depot(databases: dict[str, Any], layout: fs.Layout) -> None:
    db = databases[layout.name]
    # Only a point has a distance: ArangoDB measures a polygon from its centroid.
    query = (
        "FOR d IN @@sites FILTER d.location.type == 'Point' "
        "AND GEO_DISTANCE(@depot, d.location) <= 5000 RETURN d._key"
    )
    bind_vars = {"@sites": layout.labels["Site"], "depot": BY_ID["G1"].params["depot"]}
    assert sorted(db.aql.execute(query, bind_vars=bind_vars)) == sorted(BY_ID["G1"].answer or ())
    plan = _plan(db, query, bind_vars)
    assert "IndexNode" in plan and "EnumerateCollectionNode" not in plan


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_the_sites_outside_the_district_with_a_geo_index(
    databases: dict[str, Any], layout: fs.Layout
) -> None:
    # With the index, ArangoDB takes `GEO_CONTAINS(...) == false`, which the
    # translator writes, for `GEO_CONTAINS(...)` and then finds nothing. A test
    # inside a function call is left to run as written.
    contains = "GEO_CONTAINS(@district, d.location)"
    query = f"FOR d IN @@sites FILTER IS_BOOL({contains}) AND NOT {contains} {_only(layout, 'Site')} RETURN d._key"
    bind_vars = {"@sites": layout.labels["Site"], "district": BY_ID["G8"].params["district"]}
    found = set(databases[layout.name].aql.execute(query, bind_vars=bind_vars))
    assert found - BY_ID["G8"].undecided == set(BY_ID["G8"].answer or ())


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_the_vector_index_finds_the_frustrated_tickets(
    vector_databases: dict[str, Any], layout: fs.Layout
) -> None:
    db = vector_databases[layout.name]
    # The score is bound once: ArangoDB refuses the function in SORT and RETURN both.
    query = (
        f"FOR d IN @@tickets {_only(layout, 'Ticket').replace('AND', 'FILTER')} "
        "LET s = APPROX_NEAR_COSINE(d.bodyEmbedding, @vector) SORT s DESC LIMIT 4 RETURN d._key"
    )
    bind_vars = {"@tickets": layout.labels["Ticket"], "vector": BY_ID["V1"].params["vector"]}
    assert list(db.aql.execute(query, bind_vars=bind_vars)) == list(BY_ID["V1"].answer or ())
    assert "EnumerateNearVectorNode" in _plan(db, query, bind_vars)
