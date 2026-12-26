"""The field service data says what its questions claim, without a database.

Later search work is judged by the answers in ``questions.yml``, so whatever
can be checked without this project's translator is checked here. Geo and text
answers are ArangoDB's to decide:
``tests/integration/test_field_service_live.py``.
"""

from __future__ import annotations

from collections import Counter

import pytest

from arango_cypher.parser import parse_cypher
from tests.helpers import field_service as fs

DATA = fs.field_service()
QUESTIONS = fs.questions()
BY_ID = {q.id: q for q in QUESTIONS}
FRUSTRATED = DATA.query_embeddings["the customer is frustrated"]


def test_the_question_ids_are_unique() -> None:
    assert len(BY_ID) == len(QUESTIONS)


@pytest.mark.parametrize("question", QUESTIONS, ids=lambda q: q.id)
def test_a_question_is_well_formed(question: fs.Question) -> None:
    parse_cypher(question.cypher)  # also those the translator cannot answer yet
    assert sum(x is not None for x in (question.answer, question.counts, question.refused)) == 1
    assert question.needs <= {"text", "geo", "vector"}
    assert question.waits_for in {None, "WP-CY-GEO", "WP-CY-TEXT", "WP-CY-VEC"}
    assert all(f"${name}" in question.cypher for name in question.params)
    keys = {r["key"] for rows in DATA.records.values() for r in rows}
    named = [*(question.answer or ()), *question.undecided, *(question.counts or ())]
    assert set(named) <= keys and len(named) == len(set(named))


def test_plain_questions_have_the_answers_the_records_give() -> None:
    tickets = DATA.records["Ticket"]
    assert [t["key"] for t in tickets if t["status"] == "closed"] == list(BY_ID["N1"].answer or ())
    assert Counter(t["site"] for t in tickets) == BY_ID["N2"].counts
    assert Counter(t["customer"] for t in tickets) == BY_ID["N3"].counts


def test_vector_questions_have_the_answers_exact_similarity_gives() -> None:
    nearest = fs.nearest(DATA, "Ticket", FRUSTRATED, 4)
    assert nearest == list(BY_ID["V1"].answer or ())
    assert [k for k in nearest if DATA.record(k)["status"] == "open"] == list(BY_ID["V2"].answer or ())
    inside = BY_ID["G3"].answer or ()
    assert [k for k in nearest if DATA.record(k)["site"] in inside] == list(BY_ID["X2"].answer or ())


def test_the_nearest_neighbours_are_not_close_calls() -> None:
    # An approximate index and a rounded score must not be able to swap them.
    nearest = fs.nearest(DATA, "Ticket", FRUSTRATED, 5)
    scores = [fs.cosine(FRUSTRATED, DATA.record(k)["bodyEmbedding"]) for k in nearest]
    assert all(a - b > 0.004 for a, b in zip(scores, scores[1:], strict=False)), scores


def test_a_combined_question_agrees_with_its_parts() -> None:
    late, near = BY_ID["T1"].answer or (), BY_ID["G1"].answer or ()
    assert [k for k in late if DATA.record(k)["site"] in near] == list(BY_ID["X1"].answer or ())
    assert {DATA.record(k)["customer"] for k in late} == set(BY_ID["T3"].answer or ())


def test_a_note_would_win_each_ticket_search_if_it_were_let_in() -> None:
    [ticket], [note] = (fs.nearest(DATA, label, FRUSTRATED, 1) for label in ("Ticket", "Note"))
    ticket_score, note_score = (
        fs.cosine(FRUSTRATED, DATA.record(k)["bodyEmbedding"]) for k in (ticket, note)
    )
    assert note_score > ticket_score
    assert "Late delivery" in DATA.record("n1")["body"]


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_a_layout_holds_every_record_and_relationship(layout: fs.Layout) -> None:
    docs = {f"{name}/{d['_key']}": d for name, rows in fs.documents(DATA, layout).items() for d in rows}
    assert len(docs) == sum(map(len, DATA.records.values())) == 65
    links = [e for rows in fs.edges(DATA, layout).values() for e in rows]
    assert len(links) == 2 * len(DATA.records["Ticket"])
    assert {e[end] for e in links for end in ("_from", "_to")} <= docs.keys()


def test_null_and_missing_stay_apart() -> None:
    docs = {d["_key"]: d for rows in fs.documents(DATA, fs.COLLECTIONS).values() for d in rows}
    assert docs["unsurveyed"]["location"] is None and "location" not in docs["unplaced"]
    assert docs["t39"]["body"] is None and "body" not in docs["t38"]
