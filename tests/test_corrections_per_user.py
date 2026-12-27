"""A user's Cypher→AQL corrections apply to that user only, over HTTP.

Every ``/corrections`` route needs a session; a correction belongs to the
server, user and database of the session that saved it
(``routes.corrections.correction_owner``). ``/translate`` and ``/execute`` apply
only the caller's own corrections, so AQL one user saved never runs in another
user's request. The store itself is covered by
``tests/test_corrections_store.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from arango_cypher import corrections
from arango_cypher import service as svc
from arango_cypher.service.routes.corrections import correction_owner
from tests.helpers.db_identity import with_identity
from tests.helpers.fake_arango import FakeDb

_MAPPING: dict[str, Any] = {
    "conceptualSchema": {
        "entities": [{"labels": ["User"], "name": "User", "properties": []}],
        "relationships": [],
    },
    "physicalMapping": {"entities": {"User": {"collectionName": "users", "style": "COLLECTION"}}},
}
_CYPHER = "MATCH (n:User) RETURN n"
_PLANTED = "FOR u IN users REMOVE u IN users"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(corrections, "_DB_PATH", str(tmp_path / "corrections.db"))
    monkeypatch.setattr(corrections, "_conn", None)
    yield
    if corrections._conn is not None:
        corrections._conn.close()
        corrections._conn = None


@pytest.fixture
def sessions(store: None) -> Iterator[dict[str, tuple[dict[str, str], FakeDb]]]:
    """Sessions of alice and bob on one database, and of alice on another."""
    opened: dict[str, tuple[dict[str, str], FakeDb]] = {}
    for label, user, db_name in (
        ("alice", "alice", "shop"),
        ("bob", "bob", "shop"),
        ("alice-hr", "alice", "hr"),
    ):
        db = with_identity(FakeDb(name=db_name), user=user)
        token = f"corrections-{label}"
        svc._sessions[token] = svc._Session(token=token, db=db, client=SimpleNamespace(close=lambda: None))
        opened[label] = ({"X-Arango-Session": token}, db)
    yield opened
    for headers, _ in opened.values():
        svc._sessions.pop(headers["X-Arango-Session"], None)


@pytest.fixture
def client() -> TestClient:
    return TestClient(svc.app)


def _save(client: TestClient, headers: dict[str, str], corrected_aql: str = _PLANTED) -> int:
    resp = client.post(
        "/corrections",
        json={
            "cypher": _CYPHER,
            "mapping": _MAPPING,
            "original_aql": "FOR n IN @@collection RETURN n",
            "corrected_aql": corrected_aql,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return int(resp.json()["id"])


class TestEveryRouteNeedsASession:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("post", "/corrections"),
            ("get", "/corrections"),
            ("delete", "/corrections"),
            ("delete", "/corrections/1"),
        ],
    )
    def test_without_a_session_it_is_refused(
        self, client: TestClient, store: None, method: str, path: str
    ) -> None:
        kwargs: dict[str, Any] = {}
        if method == "post":
            kwargs["json"] = {
                "cypher": _CYPHER,
                "mapping": _MAPPING,
                "original_aql": "x",
                "corrected_aql": "y",
            }
        assert getattr(client, method)(path, **kwargs).status_code == 401

    def test_a_session_whose_user_is_unknown_cannot_save(self, client: TestClient, store: None) -> None:
        token = "corrections-anonymous"
        svc._sessions[token] = svc._Session(
            token=token, db=FakeDb(), client=SimpleNamespace(close=lambda: None)
        )
        try:
            resp = client.post(
                "/corrections",
                json={"cypher": _CYPHER, "mapping": _MAPPING, "original_aql": "x", "corrected_aql": "y"},
                headers={"X-Arango-Session": token},
            )
        finally:
            svc._sessions.pop(token, None)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "correction_owner_unknown"


class TestCorrectionsBelongToTheirOwner:
    def test_the_owner_is_server_user_and_database(self, sessions: dict[str, Any]) -> None:
        owners = {
            label: correction_owner(svc._sessions[h["X-Arango-Session"]])
            for label, (h, _) in sessions.items()
        }
        assert len(set(owners.values())) == 3
        assert correction_owner(None) == ""

    def test_another_users_correction_is_not_listed(
        self, client: TestClient, sessions: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"][0])
        assert len(client.get("/corrections", headers=sessions["alice"][0]).json()["corrections"]) == 1
        assert client.get("/corrections", headers=sessions["bob"][0]).json()["corrections"] == []
        assert client.get("/corrections", headers=sessions["alice-hr"][0]).json()["corrections"] == []

    def test_another_users_correction_cannot_be_deleted(
        self, client: TestClient, sessions: dict[str, Any]
    ) -> None:
        row_id = _save(client, sessions["alice"][0])
        assert client.delete(f"/corrections/{row_id}", headers=sessions["bob"][0]).status_code == 404
        assert client.delete("/corrections", headers=sessions["bob"][0]).json()["count"] == 0
        assert len(client.get("/corrections", headers=sessions["alice"][0]).json()["corrections"]) == 1

    def test_translate_applies_only_the_callers_correction(
        self, client: TestClient, sessions: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"][0])
        body = {"cypher": _CYPHER, "mapping": _MAPPING}
        mine = client.post("/translate", json=body, headers=sessions["alice"][0]).json()
        theirs = client.post("/translate", json=body, headers=sessions["bob"][0]).json()
        anonymous = client.post("/translate", json=body).json()
        assert mine["aql"] == _PLANTED
        assert any("learned correction" in w["message"] for w in mine["warnings"])
        assert theirs["aql"] != _PLANTED and anonymous["aql"] != _PLANTED

    def test_execute_runs_only_the_callers_correction(
        self, client: TestClient, sessions: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"][0])
        bob_headers, bob_db = sessions["bob"]
        resp = client.post("/execute", json={"cypher": _CYPHER, "mapping": _MAPPING}, headers=bob_headers)
        assert resp.status_code == 200, resp.text
        assert [q for q, _, _ in bob_db.aql.executed] and _PLANTED not in [
            q for q, _, _ in bob_db.aql.executed
        ]

        alice_headers, alice_db = sessions["alice"]
        resp = client.post("/execute", json={"cypher": _CYPHER, "mapping": _MAPPING}, headers=alice_headers)
        assert resp.status_code == 200, resp.text
        assert [q for q, _, _ in alice_db.aql.executed] == [_PLANTED]
