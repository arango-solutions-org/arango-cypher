"""Local-learning correction stores —
``/corrections{,/<id>}`` (Cypher→AQL fixes) and
``/nl-corrections{,/<id>}`` (NL→Cypher few-shot pairs).

Cypher→AQL corrections fix the transpiler's output for a specific
``(cypher, mapping)`` pair. NL corrections operate one layer higher:
they capture approved ``(natural_language_question, cypher)`` pairs
and feed them into the FewShotIndex BM25 corpus so future similar
questions benefit. The two stores are deliberately separate — they
have different lookup keys, different lifecycle triggers, and
different callers.

A Cypher→AQL correction belongs to the user who saved it
(:func:`correction_owner`): every ``/corrections`` route needs a session, and
``/translate`` / ``/execute`` apply only the caller's own corrections, so
AQL one user saved never runs in another user's request.
"""

from __future__ import annotations

import time

from fastapi import Depends, HTTPException

from ... import corrections as _corrections
from ... import nl_corrections as _nl_corrections
from ...schema_acquire import schema_scope_key
from ..app import app
from ..models import CorrectionRequest, NLCorrectionRequest
from ..observability import log_endpoint_timing
from ..security import _check_compute_rate_limit, _get_session, _Session


def correction_owner(session: _Session | None) -> str:
    """Whose corrections *session* reads and writes: the server, user and
    database its handle connects to (the key the schema cache uses), or
    ``""`` when there is no session or its user cannot be told."""
    return schema_scope_key(session.db) if session is not None else ""


def _require_owner(session: _Session) -> str:
    owner = correction_owner(session)
    if not owner:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "corrections need a session whose server and user are known",
                "code": "correction_owner_unknown",
            },
        )
    return owner


@app.post("/corrections", dependencies=[Depends(_check_compute_rate_limit)])
def save_correction(
    req: CorrectionRequest,
    session: _Session = Depends(_get_session),
):
    """Save a user-corrected AQL query for the caller's future reuse."""
    owner = _require_owner(session)
    t0 = time.perf_counter()
    row_id = _corrections.save(
        owner=owner,
        cypher=req.cypher,
        mapping=req.mapping,
        database=req.database,
        original_aql=req.original_aql,
        corrected_aql=req.corrected_aql,
        bind_vars=req.bind_vars,
        note=req.note,
    )
    log_endpoint_timing(
        "/corrections",
        round((time.perf_counter() - t0) * 1000, 1),
        action="save",
        correction_id=row_id,
    )
    return {"id": row_id, "status": "saved"}


@app.get("/corrections", dependencies=[Depends(_check_compute_rate_limit)])
def list_corrections(
    limit: int = 100,
    session: _Session = Depends(_get_session),
):
    """List the caller's corrections, most recent first."""
    owner = _require_owner(session)
    t0 = time.perf_counter()
    items = _corrections.list_all(limit=limit, owner=owner)
    log_endpoint_timing(
        "/corrections",
        round((time.perf_counter() - t0) * 1000, 1),
        action="list",
        items=len(items),
        limit=limit,
    )
    return {
        "corrections": [
            {
                "id": c.id,
                "cypher": c.cypher,
                "mapping_hash": c.mapping_hash,
                "database": c.database,
                "original_aql": c.original_aql,
                "corrected_aql": c.corrected_aql,
                "bind_vars": c.bind_vars,
                "created_at": c.created_at,
                "note": c.note,
            }
            for c in items
        ]
    }


@app.delete("/corrections/{correction_id}", dependencies=[Depends(_check_compute_rate_limit)])
def delete_correction(
    correction_id: int,
    session: _Session = Depends(_get_session),
):
    """Delete one of the caller's corrections."""
    owner = _require_owner(session)
    t0 = time.perf_counter()
    found = _corrections.delete(correction_id, owner=owner)
    log_endpoint_timing(
        "/corrections/{id}",
        round((time.perf_counter() - t0) * 1000, 1),
        action="delete",
        correction_id=correction_id,
        found=bool(found),
    )
    if not found:
        raise HTTPException(status_code=404, detail="Correction not found")
    return {"status": "deleted"}


@app.delete("/corrections", dependencies=[Depends(_check_compute_rate_limit)])
def delete_all_corrections(
    session: _Session = Depends(_get_session),
):
    """Delete all of the caller's corrections."""
    owner = _require_owner(session)
    t0 = time.perf_counter()
    count = _corrections.delete_all(owner=owner)
    log_endpoint_timing(
        "/corrections",
        round((time.perf_counter() - t0) * 1000, 1),
        action="delete_all",
        deleted=count,
    )
    return {"status": "deleted", "count": count}


@app.post("/nl-corrections", dependencies=[Depends(_check_compute_rate_limit)])
def save_nl_correction(
    req: NLCorrectionRequest,
    session: _Session = Depends(_get_session),
):
    """Save an approved (NL question → Cypher) pair for the caller's
    few-shot retrieval.

    The pair joins the BM25 corpus of the caller's own ``POST /nl2cypher``
    requests (``fewshot_index_for_owner``); no other user's prompt sees it.
    The FewShotIndex cache is invalidated synchronously before this endpoint
    returns, so the improvement takes effect on the very next translation
    request.
    """
    owner = _require_owner(session)
    t0 = time.perf_counter()
    try:
        row_id = _nl_corrections.save(
            owner=owner,
            question=req.question,
            cypher=req.cypher,
            mapping=req.mapping or None,
            database=req.database,
            note=req.note,
        )
    except ValueError as exc:
        log_endpoint_timing(
            "/nl-corrections",
            round((time.perf_counter() - t0) * 1000, 1),
            action="save",
            status="error",
            error_type="ValueError",
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log_endpoint_timing(
        "/nl-corrections",
        round((time.perf_counter() - t0) * 1000, 1),
        action="save",
        correction_id=row_id,
    )
    return {"id": row_id, "status": "saved"}


@app.get("/nl-corrections", dependencies=[Depends(_check_compute_rate_limit)])
def list_nl_corrections(
    limit: int = 100,
    session: _Session = Depends(_get_session),
):
    """List the caller's NL corrections, most recent first."""
    owner = _require_owner(session)
    t0 = time.perf_counter()
    items = _nl_corrections.list_all(limit=limit, owner=owner)
    log_endpoint_timing(
        "/nl-corrections",
        round((time.perf_counter() - t0) * 1000, 1),
        action="list",
        items=len(items),
        limit=limit,
    )
    return {
        "corrections": [
            {
                "id": c.id,
                "question": c.question,
                "cypher": c.cypher,
                "mapping_hash": c.mapping_hash,
                "database": c.database,
                "created_at": c.created_at,
                "note": c.note,
            }
            for c in items
        ]
    }


@app.delete("/nl-corrections/{correction_id}", dependencies=[Depends(_check_compute_rate_limit)])
def delete_nl_correction(
    correction_id: int,
    session: _Session = Depends(_get_session),
):
    """Delete one of the caller's NL corrections; 404 when it is not theirs."""
    owner = _require_owner(session)
    t0 = time.perf_counter()
    found = _nl_corrections.delete(correction_id, owner=owner)
    log_endpoint_timing(
        "/nl-corrections/{id}",
        round((time.perf_counter() - t0) * 1000, 1),
        action="delete",
        correction_id=correction_id,
        found=bool(found),
    )
    if not found:
        raise HTTPException(status_code=404, detail="NL correction not found")
    return {"status": "deleted"}


@app.delete("/nl-corrections", dependencies=[Depends(_check_compute_rate_limit)])
def delete_all_nl_corrections(
    session: _Session = Depends(_get_session),
):
    """Delete all of the caller's NL corrections."""
    owner = _require_owner(session)
    t0 = time.perf_counter()
    count = _nl_corrections.delete_all(owner=owner)
    log_endpoint_timing(
        "/nl-corrections",
        round((time.perf_counter() - t0) * 1000, 1),
        action="delete_all",
        deleted=count,
    )
    return {"status": "deleted", "count": count}
