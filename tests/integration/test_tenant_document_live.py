"""Layer 5 refuses reads by document id on ArangoDB.

``RETURN DOCUMENT('Asset/b1')`` has no collection access in its plan,
only a CalculationNode, and reads whichever document it names; so do
``CALL()`` / ``APPLY()`` naming ``DOCUMENT`` and a user-defined function.
Each is checked against a real EXPLAIN, after Layer 4 has rewritten it.
The unit counterparts are ``TestDocumentReads`` in
``tests/test_tenant_plan_validator.py`` and
``tests/test_tenant_plan_functions.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango import ArangoClient

from arango_cypher.tenant_ast_aql import inject_tenant_scope
from arango_cypher.tenant_plan_validator import TenantScopeViolation, validate_plan
from tests.test_tenant_plan_validator import (
    _FakeSession,
    _global_only_manifest,
    _manifest,
    _sharding_profile,
)

pytestmark = pytest.mark.integration

_DB = "arango_cypher_tenant_document_it"
_A = "tenant-A-uuid"
_B = "tenant-B-uuid"
_UDF = "TENANTIT::GET"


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
        database.create_collection("Asset").import_bulk(
            [
                {"_key": "a1", "TENANT_HEX_ID": _A, "name": "a1"},
                {"_key": "b1", "TENANT_HEX_ID": _B, "name": "b1"},
            ]
        )
        database.aql.create_function(_UDF, "function (id) { return require('@arangodb').db._document(id); }")
        yield database
    finally:
        if sys_db.has_database(_DB):
            sys_db.delete_database(_DB)


_READS = [
    ("RETURN DOCUMENT('Asset/b1')", {}, "DOCUMENT_CALL"),
    ("RETURN DOCUMENT(@id)", {"id": "Asset/b1"}, "DOCUMENT_CALL"),
    ("RETURN DOCUMENT('Asset', 'b1')", {}, "DOCUMENT_CALL"),
    (
        "FOR x IN [1] FILTER DOCUMENT('Asset/b1').name == 'b1' RETURN DOCUMENT('Asset/b1')",
        {},
        "DOCUMENT_CALL",
    ),
    ("LET s = (FOR i IN 1..1 RETURN DOCUMENT('Asset/b1')) RETURN s[0]", {}, "DOCUMENT_CALL"),
    (
        "FOR s IN Asset FILTER s.TENANT_HEX_ID == @tenantId LIMIT 1 RETURN DOCUMENT('Asset/b1')",
        {"tenantId": _A},
        "DOCUMENT_CALL",
    ),
    ("RETURN CALL('DOCUMENT', 'Asset/b1')", {}, "DYNAMIC_FUNCTION_CALL"),
    ("RETURN CALL(@f, 'Asset/b1')", {"f": "DOCUMENT"}, "DYNAMIC_FUNCTION_CALL"),
    ("RETURN APPLY('DOCUMENT', ['Asset/b1'])", {}, "DYNAMIC_FUNCTION_CALL"),
    (f"RETURN {_UDF}('Asset/b1')", {}, "USER_FUNCTION_CALL"),
]


def _validate(db: Any, aql: str, bind_vars: dict[str, Any], **kwargs: Any) -> None:
    validate_plan(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=kwargs.pop("manifest", _manifest()),
        sharding_profile=kwargs.pop("sharding_profile", _sharding_profile()),
        session=kwargs.pop("session", _FakeSession()),
        **kwargs,
    )


@pytest.mark.parametrize(("aql", "bind_vars", "code"), _READS)
def test_a_read_by_id_is_refused_after_the_rewrite(
    db: Any, aql: str, bind_vars: dict[str, Any], code: str
) -> None:
    # Run directly, the query reads the document it names, whatever its tenant.
    assert [row["TENANT_HEX_ID"] for row in db.aql.execute(aql, bind_vars=bind_vars)] == [_B]

    rewritten, _, _ = inject_tenant_scope(
        db=db,
        aql=aql,
        bind_vars=bind_vars,
        manifest=_manifest(),
        sharding_profile=_sharding_profile(),
        tenant_id=_A,
        tenant_key=_A,
    )
    binds = {**bind_vars, "tenantId": _A} if "@tenantId" in rewritten else bind_vars
    with pytest.raises(TenantScopeViolation) as exc_info:
        _validate(db, rewritten, binds)
    assert exc_info.value.code == code


def test_a_certified_call_cannot_be_reused_with_another_name(db: Any) -> None:
    # The plan cache is keyed on the query text: a harmless name must not
    # certify the text for a later DOCUMENT.
    aql = "RETURN CALL(@f, 'Asset/b1')"
    for name in ("UPPER", "DOCUMENT"):
        with pytest.raises(TenantScopeViolation) as exc_info:
            _validate(db, aql, {"f": name})
        assert exc_info.value.code == "DYNAMIC_FUNCTION_CALL"


def test_a_schema_without_tenant_data_allows_it(db: Any) -> None:
    _validate(
        db,
        "RETURN DOCUMENT('Asset/b1')",
        {},
        manifest=_global_only_manifest(),
        sharding_profile={},
        collection_to_entity={"Asset": "ORG"},
        session=_FakeSession(tenant_id=None, tenant_key=None),
    )


def test_an_admin_bypass_allows_it(db: Any) -> None:
    _validate(
        db,
        "RETURN DOCUMENT('Asset/b1')",
        {},
        session=_FakeSession(is_admin=True),
        admin_bypass=True,
        bypass_reason="INCIDENT-42 cross-tenant audit",
    )
