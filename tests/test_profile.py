from __future__ import annotations

import json

import pytest
from arango_query_core import CoreError

from arango_cypher import (
    PROFILE_SCHEMA_VERSION,
    get_cypher_profile,
    validate_cypher_profile,
)
from tests.helpers.mapping_fixtures import mapping_bundle_for


def test_get_cypher_profile_json_serializable():
    p = get_cypher_profile()
    json.dumps(p)
    assert p["profile_schema_version"] == PROFILE_SCHEMA_VERSION
    assert p["translator_id"] == "arango_cypher.translate_v0"
    assert "supported" in p and "not_yet_supported" in p
    assert "MATCH" in p["supported"]["reading_clauses"]
    assert {"CREATE", "MERGE", "SET", "REMOVE", "DELETE", "FOREACH"} <= set(
        p["supported"]["updating_clauses"]
    )
    assert "complex_write_clause_pipelines" in p["not_yet_supported"]
    assert "write_clauses_create_merge_set_delete_remove" not in p["not_yet_supported"]


def test_validate_empty_cypher():
    r = validate_cypher_profile("   ")
    assert not r.ok
    assert r.first_error_code == "INVALID_ARGUMENT"


def test_validate_syntax_error_without_mapping():
    r = validate_cypher_profile("MATCH (n:User) RETURN )")
    assert not r.ok
    assert r.first_error_code == "CYPHER_SYNTAX_ERROR"


def test_validate_syntax_ok_without_mapping():
    r = validate_cypher_profile("MATCH (n:User) RETURN n")
    assert r.ok
    assert r.errors == ()


def test_validate_translate_failure_with_mapping():
    mapping = mapping_bundle_for("pg")
    r = validate_cypher_profile(
        "MERGE (a:Person {name: 'x'}) MERGE (b:Person {name: 'y'})",
        mapping=mapping,
    )
    assert not r.ok
    assert r.first_error_code == "NOT_IMPLEMENTED"


def test_validate_ok_with_mapping():
    mapping = mapping_bundle_for("pg")
    r = validate_cypher_profile("MATCH (n:User) RETURN n.name", mapping=mapping)
    assert r.ok


def test_validate_multiple_rel_types():
    # Several relationship types are supported (PRD §8.2); one the mapping
    # does not know is still an error.
    mapping = mapping_bundle_for("movies_pg")
    assert validate_cypher_profile(
        "MATCH (p:Person)-[:ACTED_IN|DIRECTED]->(m:Movie) RETURN p", mapping=mapping
    ).ok
    r = validate_cypher_profile("MATCH (p:Person)-[:ACTED_IN|NOPE]->(m:Movie) RETURN p", mapping=mapping)
    assert not r.ok


# Each declared capability and limit below is tied to a real translation, so the
# profile cannot drift from the translator (docs/cypher_capability_matrix.md).


def _translates(cypher: str, mapping_name: str = "movies_pg", **kwargs) -> bool:
    from arango_cypher import translate

    try:
        translate(cypher, mapping=mapping_bundle_for(mapping_name), **kwargs)
    except Exception:
        return False
    return True


def _plan_steps(cypher: str, mapping_name: str = "pg") -> int:
    from arango_cypher import translate_plan

    return len(translate_plan(cypher, mapping=mapping_bundle_for(mapping_name)).steps)


def test_profile_lists_each_capability_once():
    p = get_cypher_profile()
    nys = p["not_yet_supported"]
    assert len(nys) == len(set(nys))
    supported_names = {name for value in p["supported"].values() if isinstance(value, list) for name in value}
    assert not supported_names & set(nys)
    assert set(p["not_yet_supported_notes"]) <= set(nys)


def test_profile_supported_capabilities_translate():
    p = get_cypher_profile()
    s = p["supported"]
    assert "multiple_relationship_types_per_hop" in s["match_features"]
    assert _translates("MATCH (p:Person)-[:ACTED_IN|DIRECTED]->(m:Movie) RETURN p.name")
    assert "named_paths" in s["match_features"]
    assert _translates("MATCH path = (p:Person)-[:ACTED_IN]->(m:Movie) RETURN length(path)")
    assert "shortest_path_bound_endpoints" in s["match_features"]
    assert _translates(
        "MATCH (a:Person {name: 'A'}), (b:Person {name: 'B'}) "
        "MATCH p = shortestPath((a)-[:ACTED_IN*]-(b)) RETURN length(p)"
    )
    assert "positional_dollar_param" in s["parameters"]
    assert _translates("MATCH (p:Person) WHERE p.name = $0 RETURN p", params={"0": "x"})
    assert "list_quantifiers_three_valued" in s["where_features"]
    assert _translates("RETURN all(x IN [1, null] WHERE x > 0) AS q")
    assert "constant_temporal_expressions" in s["temporal"]
    assert _translates("RETURN date('2020-01-02') AS d, time('12:00') AS t")
    assert _translates("MATCH (p:Person) RETURN date(p.name).year AS y")


def test_profile_procedures_are_registered_ones():
    from arango_cypher import procedures

    p = get_cypher_profile()
    for name in p["supported"]["procedures"]:
        assert callable(getattr(procedures, name))


def test_profile_multi_statement_plans():
    # translate() refuses these and names translate_plan(); the plan splits them.
    s = get_cypher_profile()["supported"]["multi_statement_plans"]
    assert {"unwind_with_write_pipelines", "same_collection_multi_write"} <= set(s)
    write_pipeline = "UNWIND ['a', 'b'] AS name WITH name CREATE (:User {name: name})"
    same_collection = "MERGE (a:User {name: 'x'}) MERGE (b:User {name: 'y'})"
    reads_own_write = "CREATE (u:User {name: 'x'}) WITH u MATCH (v:User) SET v.seen = true"
    for cypher in (same_collection, reads_own_write):
        assert not _translates(cypher, "pg")
    for cypher in (write_pipeline, same_collection, reads_own_write):
        assert _plan_steps(cypher) >= 2


def test_profile_not_yet_supported_are_refused():
    nys = set(get_cypher_profile()["not_yet_supported"])
    refused = {
        "multiple_relationship_types_in_writes": (
            "MATCH (a:Person), (m:Movie) CREATE (a)-[:ACTED_IN|DIRECTED]->(m)"
        ),
        "temporal_functions_over_runtime_values": "MATCH (p:Person) RETURN time(p.name) AS t",
        "neo4j_builtin_procedures": "CALL db.labels()",
        "all_shortest_paths": (
            "MATCH (a:Person {name: 'A'}), (b:Person {name: 'B'}) "
            "MATCH p = allShortestPaths((a)-[:ACTED_IN*]-(b)) RETURN p"
        ),
    }
    for name, cypher in refused.items():
        assert name in nys
        assert not _translates(cypher), name
    assert not _translates("MATCH (p:Person) RETURN time(p.name) AS t", temporal_strings=True)


def test_profile_mapped_property_fields():
    # A mapping property stored under another field is read and written there;
    # a map of keys not known before it runs is refused for such an entity.
    from arango_query_core import MappingBundle

    from arango_cypher import translate

    p = get_cypher_profile()
    assert "mapped_property_fields" in p["supported"]["property_access"]
    assert "property_field_renaming" not in p["not_yet_supported"]
    assert "map_writes_to_renamed_properties" in p["not_yet_supported"]
    bundle = MappingBundle(
        conceptual_schema={
            "entities": [{"name": "Item", "labels": ["Item"], "properties": [{"name": "title"}]}],
            "relationships": [],
        },
        physical_mapping={
            "entities": {
                "Item": {
                    "style": "COLLECTION",
                    "collectionName": "products",
                    "properties": {"title": {"field": "productName", "type": "string"}},
                }
            },
            "relationships": {},
        },
        metadata={},
    )
    reads = translate("MATCH (i:Item) WHERE i.title = 'Chai' RETURN i.title", mapping=bundle)
    writes = translate("CREATE (i:Item {title: 'Chai'})", mapping=bundle)
    for out in (reads, writes):
        assert "productName" in out.aql
        assert ".title" not in out.aql and "title:" not in out.aql
    with pytest.raises(CoreError, match="stores properties under other names"):
        translate("MATCH (i:Item) SET i += $m", mapping=bundle, params={"m": {}})
