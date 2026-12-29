"""A user's NL corrections steer that user's prompts only, over HTTP.

Every ``/nl-corrections`` route needs a session; a correction belongs to the
server, user and database of the session that saved it
(``routes.corrections.correction_owner``). ``/nl2cypher`` retrieves few-shot
examples from the seed corpus plus the caller's own corrections
(``_core.fewshot_index_for_owner``), so a pair one user saved never reaches
another user's prompt. The store and the per-owner index are covered by
``tests/test_nl_corrections.py``.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from arango_cypher import nl2cypher, nl_corrections
from arango_cypher import service as svc
from arango_cypher.nl2cypher import _core as nl2cypher_core
from arango_cypher.service.routes import nl as nl_routes
from arango_cypher.service.routes.corrections import correction_owner
from tests.helpers.db_identity import with_identity
from tests.helpers.fake_arango import FakeDb

_PLANTED_QUESTION = "List every wombat wrangler"
_PLANTED_CYPHER = "MATCH (w:Wombat) RETURN w"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(nl_corrections, "_DB_PATH", str(tmp_path / "nl_corrections.db"))
    monkeypatch.setattr(nl_corrections, "_conn", None)
    monkeypatch.setattr(nl_corrections, "_invalidation_listeners", [])
    monkeypatch.setattr(nl2cypher_core, "_DEFAULT_FEWSHOT_INDEX", None)
    monkeypatch.setattr(nl2cypher_core, "_DEFAULT_FEWSHOT_RESOLVED", False)
    monkeypatch.setattr(nl2cypher_core, "_DEFAULT_FEWSHOT_INVALIDATION_REGISTERED", False)
    monkeypatch.setattr(nl2cypher_core, "_OWNER_FEWSHOT_INDEXES", OrderedDict())
    yield
    if nl_corrections._conn is not None:
        nl_corrections._conn.close()
        nl_corrections._conn = None


def _open(token: str, db: Any, **extra: Any) -> dict[str, str]:
    svc._sessions[token] = svc._Session(
        token=token, db=db, client=SimpleNamespace(close=lambda: None), **extra
    )
    return {"X-Arango-Session": token}


@pytest.fixture
def sessions(store: None) -> Iterator[dict[str, dict[str, str]]]:
    """Header sets for alice and bob on one database, and alice on another."""
    opened = {
        label: _open(f"nl-corrections-{label}", with_identity(FakeDb(name=db_name), user=user))
        for label, user, db_name in (
            ("alice", "alice", "shop"),
            ("bob", "bob", "shop"),
            ("alice-hr", "alice", "hr"),
        )
    }
    yield opened
    for headers in opened.values():
        svc._sessions.pop(headers["X-Arango-Session"], None)


@pytest.fixture
def client() -> TestClient:
    return TestClient(svc.app)


def _save(client: TestClient, headers: dict[str, str], question: str = _PLANTED_QUESTION) -> int:
    resp = client.post(
        "/nl-corrections", json={"question": question, "cypher": _PLANTED_CYPHER}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    return int(resp.json()["id"])


def _listed(client: TestClient, headers: dict[str, str]) -> list[str]:
    resp = client.get("/nl-corrections", headers=headers)
    assert resp.status_code == 200, resp.text
    return [c["question"] for c in resp.json()["corrections"]]


class TestEveryRouteNeedsASession:
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("post", "/nl-corrections", {"question": "q", "cypher": "MATCH (n) RETURN n"}),
            ("get", "/nl-corrections", None),
            ("delete", "/nl-corrections", None),
            ("delete", "/nl-corrections/1", None),
        ],
    )
    def test_without_a_session_it_is_refused(
        self, client: TestClient, store: None, method: str, path: str, body: Any
    ) -> None:
        resp = getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)
        assert resp.status_code == 401, resp.text

    def test_a_session_whose_user_is_unknown_cannot_save(self, client: TestClient, store: None) -> None:
        headers = _open("nl-corrections-anonymous", FakeDb(name="shop"))
        try:
            resp = client.post(
                "/nl-corrections", json={"question": "q", "cypher": "MATCH (n) RETURN n"}, headers=headers
            )
        finally:
            svc._sessions.pop("nl-corrections-anonymous", None)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "correction_owner_unknown"


class TestTheOwnersRoundTrip:
    def test_save_list_delete(self, client: TestClient, sessions: dict[str, dict[str, str]]) -> None:
        row_id = _save(client, sessions["alice"])
        assert _listed(client, sessions["alice"]) == [_PLANTED_QUESTION]

        resp = client.delete(f"/nl-corrections/{row_id}", headers=sessions["alice"])
        assert resp.status_code == 200
        assert resp.json() == {"status": "deleted"}
        assert _listed(client, sessions["alice"]) == []

    def test_an_empty_question_is_400(self, client: TestClient, sessions: dict[str, dict[str, str]]) -> None:
        resp = client.post(
            "/nl-corrections",
            json={"question": "   ", "cypher": "MATCH () RETURN 1"},
            headers=sessions["alice"],
        )
        assert resp.status_code == 400

    def test_a_missing_id_is_404(self, client: TestClient, sessions: dict[str, dict[str, str]]) -> None:
        assert client.delete("/nl-corrections/9999", headers=sessions["alice"]).status_code == 404

    def test_delete_all_counts_the_owners_own(
        self, client: TestClient, sessions: dict[str, dict[str, str]]
    ) -> None:
        _save(client, sessions["alice"], "Q1")
        _save(client, sessions["alice"], "Q2")
        resp = client.delete("/nl-corrections", headers=sessions["alice"])
        assert resp.json() == {"status": "deleted", "count": 2}


class TestAnotherUsersCorrections:
    def test_the_owner_is_server_user_and_database(self, sessions: dict[str, dict[str, str]]) -> None:
        owners = {
            label: correction_owner(svc._sessions[h["X-Arango-Session"]]) for label, h in sessions.items()
        }
        assert len(set(owners.values())) == 3

    def test_they_are_not_listed(self, client: TestClient, sessions: dict[str, dict[str, str]]) -> None:
        _save(client, sessions["alice"])
        assert _listed(client, sessions["bob"]) == []
        assert _listed(client, sessions["alice-hr"]) == []

    def test_they_cannot_be_deleted(self, client: TestClient, sessions: dict[str, dict[str, str]]) -> None:
        row_id = _save(client, sessions["alice"])

        assert client.delete(f"/nl-corrections/{row_id}", headers=sessions["bob"]).status_code == 404
        assert client.delete("/nl-corrections", headers=sessions["bob"]).json()["count"] == 0
        assert _listed(client, sessions["alice"]) == [_PLANTED_QUESTION]


@pytest.fixture
def fewshot_seen(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Record the few-shot index ``/nl2cypher`` hands ``nl_to_cypher``, then
    translate without an LLM."""
    seen: dict[str, Any] = {}
    real = nl2cypher.nl_to_cypher

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen["fewshot_index"] = kwargs.get("fewshot_index")
        seen["use_fewshot"] = kwargs.get("use_fewshot")
        return real(*args, **{**kwargs, "use_llm": False})

    monkeypatch.setattr(nl2cypher, "nl_to_cypher", spy)
    return seen


def _ask(client: TestClient, headers: dict[str, str] | None = None, **body: Any) -> None:
    payload = {"question": "how many wombats", "use_llm": False, "use_entity_resolution": False, **body}
    resp = client.post("/nl2cypher", json=payload, headers=headers or {})
    assert resp.status_code == 200, resp.text


def _questions(index: Any) -> list[str]:
    """The questions of the index ``/nl2cypher`` passed. It must pass one:
    with none, ``nl_to_cypher`` falls back to the process-wide index."""
    assert index is not None, "/nl2cypher passed no few-shot index"
    return [q for q, _ in index.examples]


class TestNl2CypherUsesOnlyTheCallersCorrections:
    @pytest.fixture(autouse=True)
    def _bm25(self) -> None:
        pytest.importorskip("rank_bm25")

    def test_the_callers_correction_is_in_their_prompt_examples(
        self, client: TestClient, sessions: dict[str, dict[str, str]], fewshot_seen: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"])
        _ask(client, sessions["alice"])
        assert _PLANTED_QUESTION in _questions(fewshot_seen["fewshot_index"])

    def test_another_users_correction_is_not(
        self, client: TestClient, sessions: dict[str, dict[str, str]], fewshot_seen: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"])
        for label in ("bob", "alice-hr"):
            _ask(client, sessions[label])
            assert _PLANTED_QUESTION not in _questions(fewshot_seen["fewshot_index"]), label

    def test_an_anonymous_request_gets_the_seed_examples(
        self, client: TestClient, sessions: dict[str, dict[str, str]], fewshot_seen: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"])
        _ask(client)
        assert fewshot_seen["fewshot_index"] is nl2cypher_core._get_default_fewshot_index()

    def test_the_workbenchs_body_session_token_counts(
        self, client: TestClient, sessions: dict[str, dict[str, str]], fewshot_seen: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"])
        _ask(client, session_token=sessions["alice"]["X-Arango-Session"])
        assert _PLANTED_QUESTION in _questions(fewshot_seen["fewshot_index"])

    def test_the_header_session_wins_over_the_body_token(
        self, client: TestClient, sessions: dict[str, dict[str, str]], fewshot_seen: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"])
        _ask(client, sessions["bob"], session_token=sessions["alice"]["X-Arango-Session"])
        assert _PLANTED_QUESTION not in _questions(fewshot_seen["fewshot_index"])

    def test_without_few_shot_no_index_is_passed(
        self, client: TestClient, sessions: dict[str, dict[str, str]], fewshot_seen: dict[str, Any]
    ) -> None:
        _save(client, sessions["alice"])
        _ask(client, sessions["alice"], use_fewshot=False)
        assert fewshot_seen["fewshot_index"] is None
        assert fewshot_seen["use_fewshot"] is False


class TestWhoseSessionAnNlRequestIsFrom:
    """``_nl_caller_session``'s rules, including public mode."""

    def test_public_mode_takes_only_the_authenticated_session(
        self, sessions: dict[str, dict[str, str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(nl_routes, "_PUBLIC_MODE", True)
        alice = svc._sessions[sessions["alice"]["X-Arango-Session"]]
        bob_token = sessions["bob"]["X-Arango-Session"]

        assert nl_routes._nl_caller_session(bob_token, alice, None) is alice
        assert nl_routes._nl_caller_session(bob_token, None, None) is None

    def test_a_platform_session_counts_only_through_the_header(self, store: None) -> None:
        db = with_identity(FakeDb(name="shop"), user="carol")
        headers = _open("nl-corrections-platform", db, platform_token="jwt")
        try:
            sess = svc._sessions[headers["X-Arango-Session"]]
            assert nl_routes._nl_caller_session("nl-corrections-platform", None, None) is None
            assert nl_routes._nl_caller_session("nl-corrections-platform", None, sess) is sess
        finally:
            svc._sessions.pop("nl-corrections-platform", None)

    def test_an_expired_body_session_does_not_count(
        self, sessions: dict[str, dict[str, str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        token = sessions["alice"]["X-Arango-Session"]
        monkeypatch.setattr(svc._sessions[token], "last_used", 0.0)
        assert nl_routes._nl_caller_session(token, None, None) is None

    def test_an_unknown_body_token_does_not_count(self, store: None) -> None:
        assert nl_routes._nl_caller_session("no-such-token", None, None) is None
        assert nl_routes._nl_caller_session(None, None, None) is None
