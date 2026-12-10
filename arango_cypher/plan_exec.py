"""Run a multi-statement plan in one ArangoDB stream transaction.

Multi-statement transactional execution (:class:`Statement`,
:class:`PlanExecutionError`, :func:`run_statements`) lives in
``arango_query_core`` (since 0.2.14 / 0.3.0) and is re-exported here alongside
the Cypher-plan adapter :func:`execute_plan`.
"""

from __future__ import annotations

from typing import Any

from arango_query_core import PlanExecutionError, Statement, run_statements

from .plans import TranslationPlan

__all__ = ["PlanExecutionError", "Statement", "execute_plan", "run_statements"]


def execute_plan(
    db: Any,
    plan: TranslationPlan,
    *,
    batch_size: int | None = None,
    lock_timeout: int | None = None,
) -> list[Any]:
    """Run *plan* (:func:`arango_cypher.translate_plan`) against *db*; return its result rows.

    A one-statement plan runs as a plain query, as :func:`arango_cypher.execute`
    does. A longer one runs in one stream transaction, every collection its
    steps bind declared for writing: the result step's rows are returned
    after the commit, and a failing step aborts the transaction
    (:class:`PlanExecutionError`).
    """
    if plan.result_step != len(plan.steps) - 1:
        raise ValueError("a plan's result step must be its last step")
    if plan.is_single_statement:
        q = plan.steps[0].query
        return list(db.aql.execute(q.aql, bind_vars=q.bind_vars, batch_size=batch_size))
    return run_statements(
        db,
        [Statement(step.query.to_aql_query(), step.input_param) for step in plan.steps],
        write_collections=sorted(plan.collections()),
        batch_size=batch_size,
        lock_timeout=lock_timeout,
    )
