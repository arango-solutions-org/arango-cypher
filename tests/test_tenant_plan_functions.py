"""Tests for :mod:`arango_cypher.tenant_plan_functions`: finding the AQL
function calls Layer 5 refuses in a tenant-scoped session. The shapes are
the ones ArangoDB 3.12 EXPLAIN gives (see
``tests/integration/test_tenant_document_live.py``)."""

from __future__ import annotations

from typing import Any

import pytest

from arango_cypher.tenant_plan_functions import (
    REFUSED_FUNCTIONS,
    USER_FUNCTION_CODE,
    RefusedCall,
    find_refused_call,
)


def _call(name: str, *args: dict[str, Any], kind: str = "function call") -> dict[str, Any]:
    return {"type": kind, "name": name, "subNodes": [{"type": "array", "subNodes": list(args)}]}


def _value(v: Any) -> dict[str, Any]:
    return {"type": "value", "value": v}


def _calc(expression: dict[str, Any], nid: int = 2) -> dict[str, Any]:
    return {
        "type": "CalculationNode",
        "id": nid,
        "expression": expression,
        "outVariable": {"id": 1, "name": "x"},
    }


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("DOCUMENT", "DOCUMENT_CALL"),
        ("COLLECTION_COUNT", "COLLECTION_COUNT_CALL"),
        ("COLLECTIONS", "COLLECTION_LIST_CALL"),
        ("PREGEL_RESULT", "PREGEL_RESULT_CALL"),
        ("CALL", "DYNAMIC_FUNCTION_CALL"),
        ("APPLY", "DYNAMIC_FUNCTION_CALL"),
    ],
)
def test_a_refused_builtin_in_a_calculation_is_found(name: str, code: str) -> None:
    nodes = [
        {"type": "SingletonNode", "id": 1},
        _calc(_call(name, _value("Asset/b1"))),
        {"type": "ReturnNode"},
    ]
    assert find_refused_call(nodes) == RefusedCall(code=code, name=name)


def test_a_collection_length_is_found_as_the_plan_gives_it() -> None:
    # RETURN LENGTH(Asset) / COUNT(@@c): EXPLAIN gives the call as
    # COLLECTION_COUNT over a constant array holding the collection name.
    expr = {
        "type": "function call",
        "name": "COLLECTION_COUNT",
        "subNodes": [{"type": "array", "raw": ["Asset"]}],
    }
    assert find_refused_call(_calc(expr)) == RefusedCall(
        code="COLLECTION_COUNT_CALL", name="COLLECTION_COUNT"
    )


def test_a_user_function_is_found() -> None:
    found = find_refused_call(_calc(_call("T::GET", _value("Asset/b1"), kind="user function call")))
    assert found == RefusedCall(code=USER_FUNCTION_CODE, name="T::GET")


def test_a_call_nested_in_an_expression_is_found() -> None:
    # FILTER DOCUMENT('Asset/b1').t == 'y'
    expr = {
        "type": "compare ==",
        "subNodes": [
            {"type": "attribute access", "name": "t", "subNodes": [_call("DOCUMENT", _value("Asset/b1"))]},
            _value("y"),
        ],
    }
    assert find_refused_call(_calc(expr)) == RefusedCall(code="DOCUMENT_CALL", name="DOCUMENT")


def test_a_call_in_a_fused_filter_is_found() -> None:
    node = {
        "type": "EnumerateCollectionNode",
        "collection": "Country",
        "filter": {"type": "compare ==", "subNodes": [_call("DOCUMENT", _value("Asset/b1")), _value(None)]},
    }
    assert find_refused_call(node) == RefusedCall(code="DOCUMENT_CALL", name="DOCUMENT")


def test_a_lower_case_name_is_found() -> None:
    assert find_refused_call(_calc(_call("document", _value("Asset/b1")))) == RefusedCall(
        code="DOCUMENT_CALL", name="DOCUMENT"
    )


def test_the_first_call_depth_first_is_reported() -> None:
    nodes = [_calc(_call("CALL", _value("UPPER")), nid=2), _calc(_call("DOCUMENT", _value("x")), nid=3)]
    assert find_refused_call(nodes) == RefusedCall(code="DYNAMIC_FUNCTION_CALL", name="CALL")


@pytest.mark.parametrize(
    "expression",
    [
        _call("UPPER", _value("a")),
        _call("LENGTH", _value([1])),
        _call("COUNT", {"type": "reference", "name": "rows"}),
        _call("SCHEMA_GET", _value("Asset")),
        # Names that are not calls: an attribute, a value, a variable.
        {"type": "attribute access", "name": "DOCUMENT", "subNodes": [{"type": "reference", "name": "d"}]},
        _value("DOCUMENT"),
        {"type": "reference", "name": "CALL"},
    ],
)
def test_other_expressions_are_not_refused(expression: dict[str, Any]) -> None:
    assert find_refused_call(_calc(expression)) is None


def test_an_empty_or_odd_plan_has_none() -> None:
    assert find_refused_call([]) is None
    assert find_refused_call({}) is None
    assert find_refused_call([None, 1, "DOCUMENT", {"type": "function call", "name": None}]) is None


def test_every_code_has_a_message() -> None:
    for code in {*REFUSED_FUNCTIONS.values(), USER_FUNCTION_CODE}:
        message = RefusedCall(code=code, name="F").message
        assert message.startswith("F() ")
        assert message.endswith("refused in a tenant-scoped session")
