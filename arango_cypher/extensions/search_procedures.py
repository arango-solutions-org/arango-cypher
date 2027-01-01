"""``CALL arango.search_text('Label', 'property', text[, limit]) YIELD node, score``.

Text search chooses the rows, so it is a procedure and not a function in
``WHERE`` (``docs/python_prd.md`` §7A.3). It names a label and a property, as the
rest of Cypher does, never a view or an index: the mapping says which view serves
the property (arango-query-core's search catalog, recorded when the schema is
acquired), and the label can then restrict the search.

**What matches.** A node of the label whose property holds every word of the
text, once both are read by the view's analyzer (``text_en``: case and endings do
not count). A text with no words, such as ``'?'``, matches nothing, and so does
null. ``score`` is BM25: higher is better, and only comparable within one call.

**The limit** keeps the best matches *of the label*. It is applied inside the
call, before the rest of the query, so a ``MATCH`` or ``WHERE`` after the call can
leave fewer rows. To limit last, leave it out and write
``ORDER BY score DESC LIMIT n``.

**No view, no search.** A view that does not index the property, or indexes it
with another analyzer, would match nothing and say nothing, so a property the
catalog does not list is refused (``SEARCH_INDEX_MISSING``).
"""

from __future__ import annotations

from typing import Any

from arango_query_core import CoreError, ExtensionRegistry, SearchableProperty, read_search_catalog

from .._translate_v0.naming import _pick_bind_key
from .._translate_v0.semantic_errors import semantic_error
from ..procedures import NOT_LITERAL, CompiledProcedure, SearchArgument, SearchInvocation

SEARCH_TEXT = "arango.search_text"

#: The procedures the translator calls with a :class:`SearchInvocation`.
SEARCH_PROCEDURES = frozenset({SEARCH_TEXT})

SEARCH_INDEX_MISSING = "SEARCH_INDEX_MISSING"

_NODE, _SCORE = "_search_node", "_search_score"


def compile_search_text(call: SearchInvocation, bind_vars: dict[str, Any]) -> CompiledProcedure:
    """The matches as rows of ``{node, score}``: a subquery of its own, so that
    its limit counts nothing but its own matches."""
    if not 3 <= len(call.arguments) <= 4:
        raise semantic_error(
            "InvalidNumberOfArguments",
            f"{call.name} takes ('Label', 'property', text[, limit]), got {len(call.arguments)} argument(s)",
        )
    label, prop = (
        _name(call, argument, what)
        for argument, what in zip(call.arguments, ("label", "property"), strict=False)
    )
    searched = _searchable(call, label, prop)
    text = _text(call, call.arguments[2], bind_vars)
    limit = _limit(call, call.arguments[3], bind_vars) if len(call.arguments) == 4 else None

    def bind(base: str, value: Any) -> str:
        key = _pick_bind_key(base, bind_vars)
        bind_vars[key] = value
        return f"@{key}"

    view = bind("@searchView", searched.index)
    analyzer = bind("searchAnalyzer", searched.analyzer)
    field = f"{_NODE}.{bind('searchField', searched.fields[0].split('.'))}"
    words = f"TOKENS({text}, {analyzer})"
    # ``[] ALL == x`` is true, so a text with no words would match every node.
    lines = [
        f"FOR {_NODE} IN {view}",
        f"SEARCH LENGTH({words}) > 0 AND ANALYZER({words} ALL == {field}, {analyzer})",
        f"OPTIONS {{collections: [{bind('searchCollection', searched.collection)}]}}",
    ]
    lines += [f"FILTER {test}" for test in call.label_filters(_NODE, label)]
    lines.append(f"LET {_SCORE} = BM25({_NODE})")
    if limit is not None:
        lines.append(f"SORT {_SCORE} DESC LIMIT {limit}")
    lines.append(f"RETURN {{node: {_NODE}, score: {_SCORE}}}")
    return CompiledProcedure(aql=f"({' '.join(lines)})", columns=("node", "score"))


def _name(call: SearchInvocation, argument: SearchArgument, what: str) -> str:
    """A label or property: written in the query, since it decides which AQL is
    generated."""
    if not isinstance(argument.literal, str) or not argument.literal:
        raise semantic_error(
            "InvalidArgumentType",
            f"{call.name}: the {what} must be a string written in the query, got {argument.source}",
        )
    return argument.literal


def _text(call: SearchInvocation, argument: SearchArgument, bind_vars: dict[str, Any]) -> str:
    """The searched text: a string, a parameter or any expression."""
    known = argument.literal
    if argument.parameter is not None and argument.parameter in bind_vars:
        known = bind_vars[argument.parameter]
    shown_type = argument.type if argument.type not in ("STRING", "NULL") else None
    if shown_type or not (known is NOT_LITERAL or known is None or isinstance(known, str)):
        raise semantic_error(
            "InvalidArgumentType",
            f"{call.name}: the text must be a string, got {argument.source}"
            + (f" ({shown_type})" if shown_type else ""),
        )
    if isinstance(argument.literal, str):
        key = _pick_bind_key("searchText", bind_vars)
        bind_vars[key] = argument.literal
        return f"@{key}"
    return argument.compile()


def _limit(call: SearchInvocation, argument: SearchArgument, bind_vars: dict[str, Any]) -> str:
    """The limit: a positive integer or a parameter, as AQL's ``LIMIT`` takes."""
    known = argument.literal
    if argument.parameter is not None:
        known = bind_vars.get(argument.parameter, NOT_LITERAL)
        if known is NOT_LITERAL:  # translated without its parameters
            return argument.compile()
    if isinstance(known, bool) or not isinstance(known, int) or known < 1:
        raise semantic_error(
            "InvalidArgumentType",
            f"{call.name}: the limit must be a positive integer or a parameter, got {argument.source}",
        )
    if argument.parameter is not None:
        return argument.compile()
    key = _pick_bind_key("searchLimit", bind_vars)
    bind_vars[key] = known
    return f"@{key}"


def _searchable(call: SearchInvocation, label: str, prop: str) -> SearchableProperty:
    """How *label*'s *prop* is searched, from the mapping."""
    spec = call.resolver.resolve_entity(label)
    if spec.get("style") == "UNION":
        raise CoreError(
            f"{call.name}: {label} is stored in several collections; search each of its labels",
            code="UNSUPPORTED",
        )
    catalog = read_search_catalog({"entities": {label: spec}})
    found = next((p for p in catalog.of("text") if p.prop == prop), None)
    if found is None:
        names = catalog.names("text")
        instead = f"it can search {', '.join(names)}" if names else f"no property of {label} has one"
        raise CoreError(
            f"{call.name}: {label}.{prop} has no text index that finds words; {instead}",
            code=SEARCH_INDEX_MISSING,
        )
    return found


def register_search_procedures(registry: ExtensionRegistry) -> None:
    """Register the search procedures."""
    registry.register_procedure(SEARCH_TEXT, compile_search_text)
