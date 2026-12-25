"""AQL function calls Layer 5 refuses in a tenant-scoped session.

Some AQL functions read a document by its id, so no tenant predicate can
scope them, and the plan shows them only as a function call inside an
expression, not as a collection access the walker checks:

* ``DOCUMENT(id)`` / ``DOCUMENT(collection, key)`` returns any document
  whose id it is given.
* ``CALL(name, ...)`` / ``APPLY(name, args)`` call a function chosen at
  run time, ``DOCUMENT`` among them. The name may be a bind parameter,
  and the plan-shape cache is keyed on the query text, so a harmless
  name certified once would let a later ``DOCUMENT`` through; both are
  refused whatever name they are given.
* A user-defined function (``NS::NAME``) runs server-side JavaScript,
  which can read any document.

:func:`find_refused_call` finds the first such call anywhere in a plan
node: a ``CalculationNode`` expression, a FILTER the optimizer fused into
a scan, index or traversal, or a PRUNE.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Built-in AQL functions refused in a tenant-scoped session, with the
#: violation code each is refused with.
REFUSED_FUNCTIONS: dict[str, str] = {
    "DOCUMENT": "DOCUMENT_CALL",
    "CALL": "DYNAMIC_FUNCTION_CALL",
    "APPLY": "DYNAMIC_FUNCTION_CALL",
}

#: Violation code for a call to a user-defined AQL function.
USER_FUNCTION_CODE = "USER_FUNCTION_CALL"

_REASONS: dict[str, str] = {
    "DOCUMENT_CALL": (
        "reads a document by its id, which no tenant predicate can scope "
        "(the translator emits it for startNode()/endNode(), multi-statement "
        "plans and arango.document())"
    ),
    "DYNAMIC_FUNCTION_CALL": "calls a function chosen at run time, which may be DOCUMENT()",
    USER_FUNCTION_CODE: "runs a user-defined function, whose code can read any document",
}


@dataclass(frozen=True)
class RefusedCall:
    """A refused function call found in a plan."""

    code: str
    name: str

    @property
    def message(self) -> str:
        return f"{self.name}() {_REASONS[self.code]}; refused in a tenant-scoped session"


def find_refused_call(value: Any) -> RefusedCall | None:
    """The first refused function call in *value* (a plan node, a list of
    nodes or an expression), searched depth-first; ``None`` if there is
    none.

    EXPLAIN gives a built-in call as ``{"type": "function call", "name":
    "DOCUMENT", ...}`` and a user-defined one as ``{"type": "user function
    call", "name": "NS::NAME", ...}``.
    """
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            kind = item.get("type")
            name = item.get("name")
            if kind == "function call" and isinstance(name, str):
                code = REFUSED_FUNCTIONS.get(name.upper())
                if code is not None:
                    return RefusedCall(code=code, name=name.upper())
            elif kind == "user function call":
                return RefusedCall(code=USER_FUNCTION_CODE, name=str(name))
            stack.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            stack.extend(reversed(item))
    return None
