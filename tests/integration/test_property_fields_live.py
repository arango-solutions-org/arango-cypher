"""Properties the mapping stores under other fields, run on ArangoDB.

The documents hold the stored fields (``productName``, ``unitPrice``,
``createdOn``, ``companyName``, ``body``, ``rating``, ``startYear``); the
queries name the properties (``title``, ``price``, ``added``, ``name``,
``text``, ``stars``, ``since``) through ``tests/fixtures/mappings/
renamed_fields.export.json``. Before the translator applied the mapping's
``field``, every property here read as null and every write landed under the
property's name. Translation is pinned by ``tests/test_translate_property_fields.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher import translate
from tests.helpers.mapping_fixtures import mapping_bundle_for

pytestmark = pytest.mark.integration

_DB = "arango_cypher_property_fields_it"
_M = mapping_bundle_for("renamed_fields")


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
        database = client.db(_DB, username=user, password=password)
        database.create_collection("products").import_bulk(
            [
                {
                    "_key": "chai",
                    "productName": "Chai",
                    "unitPrice": 18,
                    "createdOn": "2019-03-01",
                    "sku": "A1",
                },
                {
                    "_key": "chang",
                    "productName": "Chang",
                    "unitPrice": 19,
                    "createdOn": "2021-07-15",
                    "sku": "A2",
                },
                {
                    "_key": "syrup",
                    "productName": "Syrup",
                    "unitPrice": 10,
                    "createdOn": "2020-01-10",
                    "sku": "A3",
                },
            ]
        )
        database.create_collection("suppliers").import_bulk(
            [
                {"_key": "exotic", "companyName": "Exotic Liquids"},
                {"_key": "tokyo", "companyName": "Tokyo Traders"},
            ]
        )
        database.create_collection("books")
        database.create_collection("nodes").import_bulk(
            [
                {"_key": "r1", "type": "Review", "body": "great", "rating": 5},
                {"_key": "r2", "type": "Review", "body": "fine", "rating": 3},
            ]
        )
        database.create_collection("supplied_by", edge=True).import_bulk(
            [
                {"_from": "products/chai", "_to": "suppliers/exotic", "startYear": 2018},
                {"_from": "products/chang", "_to": "suppliers/exotic", "startYear": 2021},
                {"_from": "products/syrup", "_to": "suppliers/tokyo", "startYear": 2022},
            ]
        )
        database.create_collection("reviews", edge=True).import_bulk(
            [{"_from": "nodes/r1", "_to": "products/chang"}, {"_from": "nodes/r2", "_to": "products/syrup"}]
        )
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


def _rows(db: Any, cypher: str, **params: Any) -> list[Any]:
    q = translate(cypher, mapping=_M, params=params or None)
    return list(db.aql.execute(q.aql, bind_vars=q.bind_vars))


def test_reads_filters_and_sorts_by_the_stored_field(db: Any) -> None:
    rows = _rows(db, "MATCH (p:Product) WHERE p.price > 10 RETURN p.title, p.sku ORDER BY p.price")
    assert rows == [{"title": "Chai", "sku": "A1"}, {"title": "Chang", "sku": "A2"}]


def test_relationship_and_lpg_properties_read_their_fields(db: Any) -> None:
    rows = _rows(
        db,
        "MATCH (r:Review)-[:REVIEWS]->(p:Product)-[s:SUPPLIED_BY]->(x:Supplier) WHERE s.since >= 2020 "
        "RETURN r.text AS text, r.stars AS stars, x.name AS supplier, s.since AS since ORDER BY since",
    )
    assert rows == [
        {"text": "great", "stars": 5, "supplier": "Exotic Liquids", "since": 2021},
        {"text": "fine", "stars": 3, "supplier": "Tokyo Traders", "since": 2022},
    ]


def test_inline_match_map_and_a_declared_date_read_the_field(db: Any) -> None:
    assert _rows(db, "MATCH (p:Product {title: 'Chang'}) RETURN p.added.year AS y") == [{"y": 2021}]


def test_create_writes_the_fields(db: Any) -> None:
    _rows(db, "CREATE (:Product {title: 'Tofu', price: 23, sku: 'T1'})")
    stored = list(
        db.aql.execute("FOR p IN products FILTER p.sku == 'T1' RETURN UNSET(p, '_id', '_key', '_rev')")
    )
    assert stored == [{"productName": "Tofu", "unitPrice": 23, "sku": "T1"}]
    assert _rows(db, "MATCH (p:Product {sku: 'T1'}) RETURN p.title AS t, p.price AS c") == [
        {"t": "Tofu", "c": 23}
    ]


def test_create_from_parameter_rows_writes_the_fields(db: Any) -> None:
    _rows(
        db,
        "UNWIND $rows AS row CREATE (:Product {title: row.title, sku: row.sku})",
        rows=[{"title": "Kombu", "sku": "K1"}, {"title": "Konbu", "sku": "K2"}],
    )
    stored = list(
        db.aql.execute("FOR p IN products FILTER p.sku IN ['K1', 'K2'] SORT p.sku RETURN p.productName")
    )
    assert stored == ["Kombu", "Konbu"]


def test_merge_matches_and_updates_the_fields(db: Any) -> None:
    cypher = "MERGE (p:Product {title: 'Ikura'}) ON CREATE SET p.price = 31 ON MATCH SET p.price = 32"
    _rows(db, cypher)
    created = list(db.aql.execute("FOR p IN products FILTER p.productName == 'Ikura' RETURN p.unitPrice"))
    _rows(db, cypher)
    matched = list(db.aql.execute("FOR p IN products FILTER p.productName == 'Ikura' RETURN p.unitPrice"))
    assert (created, matched) == ([31], [32])


def test_set_set_plus_literal_and_remove_write_the_fields(db: Any) -> None:
    _rows(db, "MATCH (p:Product {sku: 'A3'}) SET p.title = 'Maple Syrup', p += {price: 11} REMOVE p.added")
    stored = list(
        db.aql.execute("FOR p IN products FILTER p.sku == 'A3' RETURN UNSET(p, '_id', '_key', '_rev')")
    )
    assert stored == [{"productName": "Maple Syrup", "unitPrice": 11, "sku": "A3"}]


def test_set_relationship_property_writes_its_field(db: Any) -> None:
    _rows(db, "MATCH (p:Product {sku: 'A1'})-[s:SUPPLIED_BY]->(x:Supplier) SET s.since = 2017")
    stored = list(db.aql.execute("FOR e IN supplied_by FILTER e._from == 'products/chai' RETURN e.startYear"))
    assert stored == [2017]
