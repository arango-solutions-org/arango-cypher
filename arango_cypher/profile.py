"""
Arango Cypher profile manifest for NL/agent integration (see docs/PRD.md §10.2).

Single source of truth for *declared* translator capabilities. Keep in sync with
docs/cypher_capability_matrix.md, the README and fail-fast behavior in translate_v0;
tests/test_profile.py translates a query for each declared capability and limit.
"""

from __future__ import annotations

import importlib.metadata
from typing import Any

PROFILE_SCHEMA_VERSION = "1"
"""Bump when the manifest shape changes incompatibly."""

DEFAULT_COMPLETENESS_BAR = "neo4j_flavored_read_plus_extensions"
TRANSLATOR_ID = "arango_cypher.translate_v0"


def distribution_version() -> str:
    try:
        return importlib.metadata.version("arango-cypher-py")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


def build_cypher_profile() -> dict[str, Any]:
    """
    JSON-serializable profile: supported surface, limitations, extension policy defaults.

    ``registered_arango_functions`` / ``registered_arango_procedures`` list what the
    registry can expose once implemented; the v0 translator still rejects unknown
    ``arango.*`` calls unless registered.
    """
    return {
        "profile_schema_version": PROFILE_SCHEMA_VERSION,
        "transpiler_version": distribution_version(),
        "translator_id": TRANSLATOR_ID,
        "completeness_bar": DEFAULT_COMPLETENESS_BAR,
        "documentation": {
            "readme_subset_anchor": "supported-cypher-subset",
            "prd_document": "docs/PRD.md",
            "prd_sections": ["§8", "§9", "§10.2"],
            "capability_matrix": "docs/cypher_capability_matrix.md",
        },
        "extensions": {
            "portable_mode_default": True,
            "namespaces": ["arango"],
            "registered_arango_functions": [],
            "registered_arango_procedures": [],
            "note": (
                "Enable ExtensionPolicy(enabled=True) for future arango.* compilers; "
                "v0 rejects unregistered extensions."
            ),
        },
        "supported": {
            "reading_clauses": ["MATCH", "OPTIONAL_MATCH", "MULTIPLE_MATCH", "UNWIND", "CALL_YIELD"],
            # These are intentionally listed despite partial coverage: callers
            # need to know that ordinary forms are accepted.  The precise
            # unsupported multi-part shapes are declared below instead of
            # incorrectly claiming that all writes are unavailable.
            "updating_clauses": ["CREATE", "MERGE", "SET", "REMOVE", "DELETE", "FOREACH"],
            "pipeline_clauses": ["WITH", "RETURN"],
            "set_operations": ["UNION", "UNION_ALL"],
            "match_features": [
                "multiple_pattern_parts",
                "multi_hop_relationships",
                "directed_relationships",
                "bounded_variable_length_relationships",
                "inline_node_properties",
                "inline_relationship_properties",
                "unlabeled_node_single_collection_inference",
                "multiple_relationship_types_per_hop",
                "named_paths",
                "shortest_path_bound_endpoints",
            ],
            "where_features": [
                "and_or_not_xor",
                "comparisons",
                "in",
                "is_null",
                "is_not_null",
                "arithmetic_binary",
                "unary_plus_minus",
                "case_expression",
                "starts_with",
                "ends_with",
                "contains",
                "list_quantifiers_three_valued",
            ],
            "return_features": [
                "projections",
                "aliases",
                "distinct",
                "order_by",
                "skip",
                "limit",
            ],
            "with_features": [
                "aggregation_count_avg_sum_min_max_collect",
                "pipeline_stages",
                "with_then_match",
            ],
            "parameters": ["named_dollar_param", "positional_dollar_param"],
            # A mapping property stored under another field (``"title": {"field":
            # "productName"}``) is read and written there (property_fields).
            "property_access": ["dot_paths_nested_documents", "mapped_property_fields"],
            "functions": [
                "size",
                "toLower",
                "toUpper",
                "coalesce",
                "type",
            ],
            "extension_functions": [
                "arango.bm25",
                "arango.tfidf",
                "arango.analyzer",
                "arango.cosine_similarity",
                "arango.l2_distance",
                "arango.approx_near_cosine",
                "arango.approx_near_l2",
                "arango.distance",
                "arango.geo_distance",
                "arango.geo_contains",
                "arango.geo_intersects",
                "arango.geo_in_range",
                "arango.geo_point",
            ],
            "extension_functions_document": [
                "arango.attributes",
                "arango.has",
                "arango.merge",
                "arango.unset",
                "arango.keep",
                "arango.zip",
                "arango.value",
                "arango.values",
                "arango.flatten",
                "arango.parse_identifier",
                "arango.document",
            ],
            "extension_procedures": [
                "arango.fulltext",
                "arango.near",
                "arango.within",
                "arango.shortest_path",
                "arango.k_shortest_paths",
                "arango.search_text",
            ],
            "embedded_relationship_styles": ["EMBEDDED"],
            # Neo4j and APOC built-ins are not among these (see not_yet_supported).
            "procedures": ["register_procedure", "register_table_procedure"],
            # Constant arguments are folded at translate time with Neo4j semantics;
            # translate(temporal_strings=True) reads stored temporal strings at run time
            # (accessors, duration arithmetic, ORDER BY by instant).
            "temporal": ["constant_temporal_expressions", "temporal_strings_option"],
            # translate() and validate_cypher_profile() refuse these shapes and name
            # translate_plan(); translate_plan() / execute_plan() run them as several
            # AQL statements in one stream transaction.
            "multi_statement_plans": [
                "unwind_with_write_pipelines",
                "writes_that_read_their_own_writes",
                "same_collection_multi_write",
            ],
        },
        "not_yet_supported": [
            "complex_write_clause_pipelines",
            "multi_label_nodes_without_label_mapping",
            "multiple_relationship_types_in_writes",
            "multiple_relationship_types_across_mapping_styles",
            "temporal_functions_over_runtime_values",
            "neo4j_builtin_procedures",
            "all_shortest_paths",
            "shortest_path_unbound_endpoints",
            "map_writes_to_renamed_properties",
        ],
        "not_yet_supported_notes": {
            "complex_write_clause_pipelines": (
                "In one statement (translate()); supported.multi_statement_plans covers them "
                "through translate_plan()."
            ),
            "multiple_relationship_types_in_writes": "CREATE / MERGE take exactly one relationship type.",
            "multiple_relationship_types_across_mapping_styles": (
                "A hop's types must share a mapping style and type-discriminated collection; "
                "a bare edge scan MATCH ()-[r:A|B]->() is refused too."
            ),
            "temporal_functions_over_runtime_values": (
                "time(), duration.between() and similar over stored values; constant "
                "arguments are folded, and date() of a stored value translates."
            ),
            "neo4j_builtin_procedures": "db.labels(), apoc.* and other Neo4j built-ins.",
            "shortest_path_unbound_endpoints": "Bind both endpoints earlier in the query first.",
            "map_writes_to_renamed_properties": (
                "SET n += $map, SET n = $map and CREATE (n:L $map) on a node or relationship whose "
                "mapping stores a property under another field; a map literal is renamed key by key."
            ),
        },
        "validation": {
            "validate_cypher_profile_behavior": (
                "Without mapping: syntax-only (ANTLR parse). "
                "With mapping: parse plus translate (same as translate())."
            ),
        },
    }
