"""A property the mapping stores under another field is read and written there.

``tests/fixtures/mappings/renamed_fields.export.json`` stores Product's
``title`` as ``productName``, ``price`` as ``unitPrice`` and ``added`` as
``createdOn``, Supplier's ``name`` as ``companyName``, the LPG Review's
``text`` as ``body``, and SUPPLIED_BY's ``since`` as ``startYear``; Book keeps
``title``. The pass is ``arango_cypher/_translate_v0/property_fields.py``; the
goldens are ``tests/fixtures/cases/property_fields.yml`` and the live run is
``tests/integration/test_property_fields_live.py``.
"""

from __future__ import annotations

import copy
import re

import pytest
from arango_query_core import CoreError, MappingBundle

from arango_cypher import translate, translate_plan
from arango_cypher._antlr.CypherParser import CypherParser
from arango_cypher._translate_v0.semantic_check import check_semantics
from arango_cypher._translate_v0.semantic_types import NODE, REL
from arango_cypher.parser import parse_cypher
from tests.helpers.mapping_fixtures import mapping_bundle_for

_M = mapping_bundle_for("renamed_fields")


def _aql(cypher: str, mapping: MappingBundle = _M, **kwargs) -> str:
    return " ".join(translate(cypher, mapping=mapping, **kwargs).aql.split())


def _with_fields(**fields: str) -> MappingBundle:
    """The fixture with Product's property fields replaced."""
    physical = copy.deepcopy(_M.physical_mapping)
    props = physical["entities"]["Product"]["properties"]
    for name, field in fields.items():
        props[name] = {**props.get(name, {}), "field": field}
    return MappingBundle(conceptual_schema=_M.conceptual_schema, physical_mapping=physical, metadata={})


# -- reads -------------------------------------------------------------------


def test_read_filter_and_sort_use_the_field_and_the_column_keeps_the_name() -> None:
    aql = _aql("MATCH (p:Product) WHERE p.price > 10 RETURN p.title, p.sku ORDER BY p.price")
    assert "p.unitPrice > 10" in aql
    assert "SORT (p.unitPrice == null), p.unitPrice" in aql
    assert "RETURN {title: p.productName, sku: p.sku}" in aql
    assert ".title" not in aql and ".price" not in aql


def test_inline_match_map_uses_the_field() -> None:
    assert "FILTER (p.productName == 'Chai')" in _aql("MATCH (p:Product {title: 'Chai'}) RETURN p")


def test_relationship_and_lpg_properties_use_their_fields() -> None:
    aql = _aql(
        "MATCH (r:Review)-[:REVIEWS]->(p:Product)-[s:SUPPLIED_BY {since: 2020}]->(x:Supplier) "
        "RETURN r.text, r.stars, x.name, s.since"
    )
    assert "s.startYear == 2020" in aql
    assert "text: r.body" in aql and "stars: r.rating" in aql
    assert "name: x.companyName" in aql and "since: s.startYear" in aql


def test_an_entity_that_stores_a_property_under_its_name_keeps_it() -> None:
    assert _aql("MATCH (b:Book) RETURN b.title") == "FOR b IN @@collection RETURN b.title"


def test_two_columns_from_one_property_keep_its_name() -> None:
    aql = _aql("MATCH (a:Product), (b:Product) RETURN a.title, b.title")
    assert "{title: a.productName, b_title: b.productName}" in aql


def test_cypher_column_names_keep_the_query_text() -> None:
    aql = _aql("MATCH (p:Product) RETURN p.title, p.price", cypher_column_names=True)
    assert '"p.title": p.productName' in aql and '"p.price": p.unitPrice' in aql


def test_a_variable_keeps_its_labels_through_with_collect_and_unwind() -> None:
    assert _aql("MATCH (p:Product) WITH p AS q RETURN q.title").endswith("RETURN q.productName")
    aql = _aql("MATCH (p:Product) WITH collect(p) AS ps UNWIND ps AS q RETURN q.title")
    assert aql.endswith("RETURN q.productName")


def test_subqueries_and_comprehensions_use_the_field() -> None:
    exists = _aql(
        "MATCH (p:Product) WHERE EXISTS { (p)-[:SUPPLIED_BY]->(x:Supplier {name: 'a'}) } RETURN p.title"
    )
    assert "companyName == 'a'" in exists and exists.endswith("RETURN p.productName")
    comprehension = _aql("MATCH (p:Product) RETURN [(p)-[:SUPPLIED_BY]->(x) | x.name] AS names")
    assert "RETURN x.companyName" in comprehension
    call = _aql(
        "MATCH (p:Product) CALL { WITH p MATCH (p)-[s:SUPPLIED_BY]->(x) RETURN s.since AS y } RETURN p.title, y"
    )
    assert "{y: s.startYear}" in call and "title: p.productName" in call


def test_aggregates_and_union_use_the_field() -> None:
    aql = _aql("MATCH (p:Product) RETURN count(p.title) AS c, avg(p.price) AS a")
    assert "(p.productName) == null" in aql and "AVG(p.unitPrice)" in aql
    union = _aql("MATCH (p:Product) RETURN p.title AS t UNION MATCH (x:Supplier) RETURN x.name AS t")
    assert "{t: p.productName}" in union and "{t: x.companyName}" in union


def test_the_declared_type_of_a_renamed_property_still_applies() -> None:
    # ``added`` is a date stored as ``createdOn``: its accessor lowers, and the
    # comparison with a date reads it as one.
    assert "DATE_YEAR(p.createdOn)" in _aql("MATCH (p:Product) RETURN p.added.year AS y")
    assert "DATE_TIMESTAMP(p.createdOn)" in _aql(
        "MATCH (p:Product) WHERE p.added > date('2020-01-01') RETURN p.title"
    )


def test_a_map_keeps_its_own_keys() -> None:
    # A row of a parameter and a parameter map are not nodes: their keys are the query's.
    aql = _aql("UNWIND $rows AS row CREATE (:Product {title: row.title})", params={"rows": []})
    assert "INSERT {productName: row.title}" in aql
    assert _aql("WITH $m AS m RETURN m.title", params={"m": {}}).endswith("m.title")


# -- writes ------------------------------------------------------------------


def test_create_merge_set_and_remove_use_the_field() -> None:
    assert "INSERT {productName: 'X', unitPrice: 1}" in _aql("CREATE (:Product {title: 'X', price: 1})")
    merge = _aql("MERGE (p:Product {title: 'X'}) ON CREATE SET p.price = 1 ON MATCH SET p.sku = 'a'")
    assert "UPSERT {productName: 'X'} INSERT {productName: 'X', unitPrice: 1} UPDATE {sku: 'a'}" in merge
    assert "UPDATE p WITH {unitPrice: 2}" in _aql("MATCH (p:Product) SET p.price = 2")
    assert '{"unitPrice": null}' in _aql("MATCH (p:Product) REMOVE p.price")
    assert "{unitPrice: x}" in _aql("MATCH (p:Product) FOREACH (x IN [1] | SET p.price = x)")
    rel = _aql("MATCH (p:Product)-[s:SUPPLIED_BY]->(x:Supplier) SET s.since = 2021")
    assert "{startYear: 2021}" in rel


def test_a_map_literal_written_whole_is_renamed_key_by_key() -> None:
    assert "MERGE(p, {productName: 'a'})" in _aql("MATCH (p:Product) SET p += {title: 'a'}")
    assert "REPLACE p WITH {productName: 'a', unitPrice: 2}" in _aql(
        "MATCH (p:Product) SET p = {title: 'a', price: 2}"
    )


@pytest.mark.parametrize(
    "cypher",
    [
        "MATCH (p:Product) SET p += $m",
        "MATCH (p:Product) SET p = $m",
        "CREATE (p:Product $m)",
        "MATCH (p:Product)-[s:SUPPLIED_BY]->(x) SET s += $m",
    ],
)
def test_a_map_of_unknown_keys_written_to_a_renamed_entity_is_refused(cypher: str) -> None:
    with pytest.raises(CoreError, match="stores properties under other names") as err:
        translate(cypher, mapping=_M, params={"m": {}})
    assert err.value.code == "UNSUPPORTED"


def test_a_map_of_unknown_keys_is_written_as_is_where_nothing_is_renamed() -> None:
    assert "MERGE(b, @m)" in _aql("MATCH (b:Book) SET b += $m", params={"m": {}})


def test_a_plan_step_reads_an_imported_variable_by_field() -> None:
    plan = translate_plan(
        "UNWIND $rows AS row CREATE (p:Product {title: row.title}) WITH p MATCH (q:Product) SET q.price = 1",
        mapping=_M,
        params={"rows": []},
    )
    text = " ".join(" ".join(s.aql.split()) for s in plan.steps)
    assert "productName: row.title" in text and "{unitPrice: 1}" in text
    assert ".title" not in text.replace("row.title", "")


# -- which mapping applies -----------------------------------------------------


def test_a_node_without_a_label_uses_the_field_every_declaration_agrees_on() -> None:
    # ``price`` is declared by Product only.
    only_products = MappingBundle(
        conceptual_schema=_M.conceptual_schema,
        physical_mapping={
            "entities": {"Product": _M.physical_mapping["entities"]["Product"]},
            "relationships": {},
        },
        metadata={},
    )
    assert _aql("MATCH (n) RETURN n.price", mapping=only_products).endswith("RETURN n.unitPrice")


def test_labels_that_disagree_on_a_field_are_refused() -> None:
    # Product stores ``title`` as ``productName``, Book as ``title``.
    with pytest.raises(CoreError, match=r"`title`.*different fields \(productName, title\)") as err:
        translate("MATCH (p:Product) WITH p MATCH (n) WHERE n.title = 'x' RETURN n", mapping=_M)
    assert err.value.code == "UNSUPPORTED"


def test_a_supertype_uses_the_field_its_members_agree_on() -> None:
    physical = copy.deepcopy(_M.physical_mapping)
    physical["entities"]["Item"] = {"style": "UNION", "members": ["Product", "Book"]}
    physical["entities"]["Product"]["properties"]["title"]["field"] = "title"
    physical["entities"]["Product"]["properties"]["sku"]["field"] = "code"
    union = MappingBundle(conceptual_schema=_M.conceptual_schema, physical_mapping=physical, metadata={})
    aql = _aql("MATCH (i:Item) RETURN i.title, i.sku", mapping=union)
    assert "i.title" in aql and "i.code" in aql
    physical["entities"]["Product"]["properties"]["title"]["field"] = "productName"
    with pytest.raises(CoreError, match="different fields"):
        translate("MATCH (i:Item) RETURN i.title", mapping=union)


# -- fields ------------------------------------------------------------------


def test_a_field_aql_reserves_or_cannot_spell_bare_is_quoted() -> None:
    assert _aql("MATCH (p:Product) RETURN p.title", mapping=_with_fields(title="limit")).endswith("p.`limit`")
    spaced = _aql("MATCH (p:Product) RETURN p.title, p.sku", mapping=_with_fields(title="product name"))
    assert "title: p.`product name`" in spaced


@pytest.mark.parametrize("field", ["x` RETURN 1 //", "a\\b", ""])
def test_a_field_that_cannot_reach_aql_safely_is_refused(field: str) -> None:
    mapping = _with_fields(title=field)
    if field == "":
        # An empty field means "not given": the property keeps its name.
        assert _aql("MATCH (p:Product) RETURN p.title", mapping=mapping).endswith("p.title")
        return
    with pytest.raises(CoreError, match="cannot be passed safely to AQL") as err:
        translate("MATCH (p:Product) RETURN p.title", mapping=mapping)
    assert err.value.code == "INVALID_MAPPING"


def test_a_mapping_without_renamed_properties_translates_as_before() -> None:
    movies = mapping_bundle_for("movies_pg")
    cypher = (
        "MATCH (p:Person {name: 'Tom'})-[r:ACTED_IN]->(m:Movie) SET r.roles = ['x'] RETURN m.title, p.born"
    )
    aql = _aql(cypher, mapping=movies)
    assert "p.name == 'Tom'" in aql and "m.title" in aql and "p.born" in aql and "roles:" in aql


# -- the semantic pass records labels -------------------------------------------


def _types(cypher: str) -> dict[str, tuple[str, frozenset[str] | None]]:
    tree = parse_cypher(cypher).tree
    out: dict[str, tuple[str, frozenset[str] | None]] = {}
    for ctx, t in check_semantics(tree).items():
        if isinstance(ctx, CypherParser.OC_AtomContext):
            out[ctx.getText()] = (t.kind, t.labels)
    return out


def test_check_semantics_returns_each_variable_with_its_labels() -> None:
    types = _types(
        "MATCH (p:Product)-[s:SUPPLIED_BY|SOURCED_FROM]->(x) MATCH (x:Supplier) RETURN p.title, s.since, x.name"
    )
    assert types["p"] == (NODE, frozenset({"Product"}))
    assert types["s"] == (REL, frozenset({"SUPPLIED_BY", "SOURCED_FROM"}))
    assert types["x"] == (NODE, frozenset({"Supplier"}))


def test_check_semantics_leaves_an_unlabeled_node_without_labels() -> None:
    assert _types("MATCH (n) RETURN n.title")["n"] == (NODE, None)


def test_no_property_reaches_the_aql_under_its_name_when_the_mapping_renames_it() -> None:
    cypher = (
        "MATCH (p:Product {title: 'a'})-[s:SUPPLIED_BY]->(x:Supplier) WHERE p.price > 1 AND s.since > 2000 "
        "WITH p, x ORDER BY p.added SET p.price = p.price + 1 RETURN p.title, x.name"
    )
    aql = _aql(cypher)
    for name in ("title", "price", "added", "since", "name"):
        assert not re.search(rf"\.{name}\b", aql), name
