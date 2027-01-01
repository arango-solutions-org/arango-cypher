"""Goldens for properties the mapping stores under other fields
(``tests/fixtures/cases/property_fields.yml``). The behaviour is pinned by
``tests/test_translate_property_fields.py`` and run on ArangoDB by
``tests/integration/test_property_fields_live.py``."""

from __future__ import annotations

import pytest

from arango_cypher import translate
from tests.helpers.mapping_fixtures import mapping_bundle_for


@pytest.mark.parametrize("case_id", ["C1433", "C1434", "C1435", "C1436", "C1437"])
def test_translate_property_fields_goldens(corpus_cases, case_id: str) -> None:
    case = next(c for c in corpus_cases if c.id == case_id)
    out = translate(case.cypher, mapping=mapping_bundle_for(case.mapping_fixture), params=case.params)

    assert case.expected_aql is not None, f"Golden AQL must be filled for {case_id}"
    assert out.aql.strip() == case.expected_aql.strip()
    assert out.bind_vars == case.expected_bind_vars
