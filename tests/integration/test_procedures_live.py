"""Table-backed procedures on ArangoDB (``arango_cypher.procedures``): the
translated ``CALL`` returns exactly the rows Neo4j would."""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient
from arango_query_core import ExtensionPolicy, ExtensionRegistry

from arango_cypher import translate
from arango_cypher.procedures import register_table_procedure
from tests.helpers.mapping_fixtures import mapping_bundle_for

pytestmark = pytest.mark.integration

_DB = "arango_cypher_procedures_it"
MAPPING = mapping_bundle_for("lpg")


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    if os.environ.get("RUN_INTEGRATION") != "1":
        pytest.skip("RUN_INTEGRATION=1 required")
    user = os.environ.get("ARANGO_USER", "root")
    password = os.environ.get("ARANGO_PASS", "openSesame")
    client = ArangoClient(hosts=os.environ.get("ARANGO_URL", "http://localhost:8529"))
    sys_db = client.db("_system", username=user, password=password)
    if sys_db.has_database(_DB):
        sys_db.delete_database(_DB)
    sys_db.create_database(_DB)
    try:
        yield client.db(_DB, username=user, password=password)
    finally:
        sys_db.delete_database(_DB)


@pytest.fixture()
def registry() -> ExtensionRegistry:
    r = ExtensionRegistry(policy=ExtensionPolicy(enabled=True))
    register_table_procedure(
        r,
        "test.my.proc(name :: STRING?, id :: INTEGER?) :: (city :: STRING?, country_code :: INTEGER?)",
        [
            {"name": "Stefan", "id": 1, "city": "Berlin", "country_code": 49},
            {"name": "Stefan", "id": 2, "city": "München", "country_code": 49},
            {"name": "Petra", "id": 1, "city": "London", "country_code": 44},
            {"name": None, "id": None, "city": "Nowhere", "country_code": 0},
        ],
    )
    register_table_procedure(
        r,
        "test.num(in :: NUMBER?) :: (out :: STRING?)",
        [{"in": 42, "out": "wisdom"}, {"in": 42.3, "out": "about right"}],
    )
    register_table_procedure(
        r, "test.labels() :: (label :: STRING?)", [{"label": "A"}, {"label": "B"}, {"label": "C"}]
    )
    register_table_procedure(r, "test.doNothing() :: ()", [])
    return r


def _rows(db: Any, query: str, registry: ExtensionRegistry, **kw: Any) -> list[Any]:
    out = translate(query, mapping=MAPPING, registry=registry, cypher_column_names=True, **kw)
    return list(db.aql.execute(out.aql, bind_vars=out.bind_vars))


def test_standalone_calls(db: Any, registry: ExtensionRegistry) -> None:
    assert _rows(db, "CALL test.my.proc('Stefan', 1)", registry) == [{"city": "Berlin", "country_code": 49}]
    assert _rows(db, "CALL test.my.proc(null, null) YIELD city", registry) == [{"city": "Nowhere"}]
    assert _rows(db, "CALL test.num(42.3)", registry) == [{"out": "about right"}]
    assert _rows(db, "CALL test.num(42)", registry) == [{"out": "wisdom"}]
    assert _rows(db, "CALL test.labels()", registry) == [{"label": "A"}, {"label": "B"}, {"label": "C"}]
    assert _rows(db, "CALL test.doNothing()", registry) == []


def test_implicit_arguments(db: Any, registry: ExtensionRegistry) -> None:
    rows = _rows(db, "CALL test.my.proc", registry, params={"name": "Stefan", "id": 2})
    assert rows == [{"city": "München", "country_code": 49}]


def test_in_query_calls(db: Any, registry: ExtensionRegistry) -> None:
    rows = _rows(
        db,
        "CALL test.my.proc('Stefan', 1) YIELD city AS town, country_code RETURN town, country_code",
        registry,
    )
    assert rows == [{"town": "Berlin", "country_code": 49}]
    rows = _rows(db, "CALL test.labels() YIELD label WHERE label <> 'B' RETURN label", registry)
    assert rows == ["A", "C"]  # a single RETURN column is returned bare
    rows = _rows(
        db,
        "CALL test.labels() YIELD label WITH count(*) AS c CALL test.labels() YIELD label RETURN c, label",
        registry,
    )
    assert rows == [{"c": 3, "label": "A"}, {"c": 3, "label": "B"}, {"c": 3, "label": "C"}]


_PEOPLE = "UNWIND [1, 2] AS n "


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # A limit or a count after the call is over the call's rows, not over those before it.
        (_PEOPLE + "CALL test.labels() YIELD label RETURN n, label ORDER BY n, label LIMIT 4",
         [(1, "A"), (1, "B"), (1, "C"), (2, "A")]),
        (_PEOPLE + "CALL test.labels() YIELD label RETURN n, count(label) AS c", [(1, 3), (2, 3)]),
        ("MATCH (u:User) CALL test.labels() YIELD label RETURN u.age AS n, count(*) AS c", [(1, 3), (2, 3)]),
        ("MATCH (u:User) CALL test.labels() YIELD label RETURN u.age AS n, label ORDER BY label, n LIMIT 3",
         [(1, "A"), (2, "A"), (1, "B")]),
        # A call before, between and after the matches.
        ("CALL test.num(42) YIELD out MATCH (u:User) RETURN u.age AS n, out", [(1, "wisdom"), (2, "wisdom")]),
        ("CALL test.ages() YIELD age MATCH (u:User) WHERE u.age = age RETURN u.age AS n, age", [(2, 2)]),
        ("MATCH (a:User) CALL test.ages() YIELD age MATCH (b:User {age: age}) RETURN a.age AS n, b.age AS m",
         [(1, 2), (2, 2)]),
        ("MATCH (u:User) UNWIND [10, 20] AS x CALL test.ages() YIELD age RETURN u.age AS n, x + age AS m",
         [(1, 12), (1, 13), (1, 22), (1, 23), (2, 12), (2, 13), (2, 22), (2, 23)]),
        ("MATCH (u:User) WITH u ORDER BY u.age LIMIT 1 CALL test.ages() YIELD age RETURN u.age AS n, age",
         [(1, 2), (1, 3)]),
    ],
)  # fmt: skip
def test_clauses_run_in_the_order_written(
    db: Any, registry: ExtensionRegistry, query: str, expected: list[tuple[Any, ...]]
) -> None:
    register_table_procedure(registry, "test.ages() :: (age :: INTEGER?)", [{"age": 2}, {"age": 3}])
    if not db.has_collection("vertices"):
        db.create_collection("vertices").insert_many(
            [{"type": "User", "labels": ["User"], "age": age} for age in (1, 2)]
        )
    rows = [tuple(row.values()) for row in _rows(db, query, registry)]
    assert (rows if "ORDER BY n" in query or "ORDER BY label" in query else sorted(rows)) == expected
